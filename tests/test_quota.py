# SPDX-License-Identifier: MPL-2.0
"""Default quota policy, RECALL_LIMIT accumulation, and rejection taxonomy."""

from __future__ import annotations

import pytest

from cyberbrain.core.error_model import ErrorType, classify_error
from cyberbrain.core.errors import ConfigurationError
from cyberbrain.core.settings import Settings
from cyberbrain.tenancy import (
    DeploymentMode,
    IdentityScope,
    OperationClass,
    authority_for_authenticated_scope,
)
from cyberbrain.tenancy.limiter import QuotaExceededError, SQLiteQuotaLimiter
from cyberbrain.tenancy.quota import QuotaLimit, QuotaPolicy, QuotaResource


def _authority():
    return authority_for_authenticated_scope(
        DeploymentMode.SINGLE_OWNER,
        scope=IdentityScope(),
        operations=frozenset(OperationClass),
    )


def test_default_quota_limits_are_enforced_for_single_owner() -> None:
    policy = Settings().quota_policy()
    assert {
        limit.resource: (limit.amount, limit.window_seconds) for limit in policy.limits
    } == {
        QuotaResource.REQUESTS: (600, 60),
        QuotaResource.WRITES: (120, 60),
        QuotaResource.RECALL_LIMIT: (30_000, 60),
        QuotaResource.DREAM_ENQUEUE: (24, 3600),
        QuotaResource.BACKGROUND_REASONING: (60, 3600),
    }


def test_m6_auto_accept_defaults_off() -> None:
    assert Settings().cognition_m6_auto_accept_enabled is False
    assert Settings(cognition_m6_auto_accept_enabled=True).cognition_m6_auto_accept_enabled is True


def test_windowed_recall_limit_accumulates_usage_within_a_window(tmp_path) -> None:
    limiter = SQLiteQuotaLimiter(
        tmp_path / "quota.sqlite",
        QuotaPolicy((QuotaLimit(QuotaResource.RECALL_LIMIT, 10, 60),)),
    )
    caller = _authority()
    limiter.reserve(caller, {QuotaResource.RECALL_LIMIT: 6}, now=10)
    with pytest.raises(QuotaExceededError):
        limiter.reserve(caller, {QuotaResource.RECALL_LIMIT: 6}, now=20)
    limiter.reserve(caller, {QuotaResource.RECALL_LIMIT: 4}, now=20)
    # Next window starts clean.
    limiter.reserve(caller, {QuotaResource.RECALL_LIMIT: 10}, now=61)


def test_windowless_recall_limit_stays_a_per_call_ceiling(tmp_path) -> None:
    limiter = SQLiteQuotaLimiter(
        tmp_path / "quota.sqlite",
        QuotaPolicy((QuotaLimit(QuotaResource.RECALL_LIMIT, 5),)),
    )
    caller = _authority()
    with pytest.raises(QuotaExceededError):
        limiter.reserve(caller, {QuotaResource.RECALL_LIMIT: 6}, now=10)
    limiter.reserve(caller, {QuotaResource.RECALL_LIMIT: 5}, now=10)
    # No accumulation: the same per-call amount is allowed again.
    limiter.reserve(caller, {QuotaResource.RECALL_LIMIT: 5}, now=20)


def test_quota_exhaustion_is_a_retryable_rate_limit_not_a_configuration_fault(
    tmp_path,
) -> None:
    limiter = SQLiteQuotaLimiter(
        tmp_path / "quota.sqlite",
        QuotaPolicy((QuotaLimit(QuotaResource.REQUESTS, 1, 60),)),
    )
    caller = _authority()
    limiter.reserve(caller, {QuotaResource.REQUESTS: 1}, now=10)

    with pytest.raises(QuotaExceededError) as exc_info:
        limiter.reserve(caller, {QuotaResource.REQUESTS: 1}, now=11)

    rejected = exc_info.value
    # Exhaustion is transient: the same request fits in a later window, so a
    # client must back off instead of reconfiguring the deployment.
    assert not isinstance(rejected, ConfigurationError)
    assert rejected.retry_after >= 1
    envelope = classify_error(rejected)
    assert envelope.type is ErrorType.RATE_LIMITED
    assert envelope.retryable is True
    assert envelope.as_dict() == {
        "error": {
            "type": "rate_limited",
            "message": "runtime quota exceeded",
            "retryable": True,
        }
    }
