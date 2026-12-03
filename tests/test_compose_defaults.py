# SPDX-License-Identifier: MPL-2.0

"""Deployment defaults must not contradict fail-closed Settings defaults."""

from __future__ import annotations

import re
from pathlib import Path

from cyberbrain.core.settings import Settings

ROOT = Path(__file__).resolve().parents[1]
BOOLEAN_DEFAULT_PATTERN = re.compile(
    r"^\s*(CYBERBRAIN_[A-Z0-9_]+):\s*\$\{[A-Z0-9_]+:-(true|false)\}\s*$",
    re.MULTILINE,
)


def test_compose_boolean_defaults_do_not_weaken_settings() -> None:
    """A shipped compose default may not turn a fail-closed setting on.

    M6 auto-accept regressed exactly this way: the code default became False
    while the compose template still defaulted to true, so a deployment copied
    from the repository silently enabled automatic self-model acceptance.
    """
    settings = Settings()
    text = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")

    contradictions: list[tuple[str, str]] = []
    for variable, default in BOOLEAN_DEFAULT_PATTERN.findall(text):
        field = variable.removeprefix("CYBERBRAIN_").lower()
        value = getattr(settings, field, None)
        if isinstance(value, bool) and value is False and default == "true":
            contradictions.append((variable, default))

    assert contradictions == []


def test_m6_auto_accept_stays_off_in_the_compose_template() -> None:
    text = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")

    assert "CYBERBRAIN_COGNITION_M6_AUTO_ACCEPT_ENABLED:-false" in text
    assert Settings().cognition_m6_auto_accept_enabled is False
