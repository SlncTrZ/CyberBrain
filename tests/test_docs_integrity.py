# SPDX-License-Identifier: MPL-2.0

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"
HISTORY = DOCS / "history"

CURRENT_DOC_FILES = {
    "README.md",
    "CURRENT_RUNTIME.md",
    "PROJECT_STATUS.md",
    "SOURCE_ACCEPTANCE.md",
    "LIVE_EVALUATION.md",
    "TENANCY_OPERATIONS.md",
    "DREAMING_ROUTING.md",
    "V2_MIGRATION_RUNBOOK.md",
    "RELATION_ROLLOUT.md",
    "OAUTH_CONNECTOR.md",
    "REEMBED_RUNBOOK.md",
    "BACKUP_RESTORE_RUNBOOK.md",
}

REFERENCE_PATTERN = re.compile(r"`([^`]+.(?:md|json|ya?ml))`")
GENERATED_REFERENCES = {
    "config/dream-routes.json",
}
# Absolute POSIX path, Windows drive path, or home-relative path.
ABSOLUTE_HOST_REFERENCE_PATTERN = re.compile(r"^(?:/|[A-Za-z]:[\\/]|~)")


def _is_absolute_host_reference(reference: str) -> bool:
    """Return True when the reference names an absolute host path, not a repo path.

    Historical deployment evidence may cite paths on the deployment host (for
    example ``/home/<user>/docker-all/docker-compose.yml``). Such references
    cannot and must not resolve inside the repository tree, and ``Path`` joining
    keeps an absolute path absolute, so they are skipped instead of reported
    missing.
    """
    return bool(ABSOLUTE_HOST_REFERENCE_PATTERN.match(reference))


def reference_resolves(source: Path, reference: str, root: Path) -> bool:
    """Return True when a backticked reference resolves for ``source``.

    Absolute host paths are treated as out of scope and always resolve.
    Otherwise the reference must exist relative to the repository root or to
    the referencing document.
    """
    if _is_absolute_host_reference(reference):
        return True

    candidates = (
        root / reference,
        source.parent / reference,
    )
    return any(candidate.exists() for candidate in candidates)


def test_docs_top_level_contains_only_current_guidance() -> None:
    actual = {path.name for path in DOCS.glob("*.md")}

    assert actual == CURRENT_DOC_FILES


def test_every_historical_document_is_explicitly_labeled() -> None:
    for path in HISTORY.glob("*.md"):
        if path.name == "README.md":
            continue
        head = "\n".join(path.read_text(encoding="utf-8").splitlines()[:8]).casefold()
        assert "historical" in head, f"{path} is missing a historical label"


def test_current_runtime_document_is_date_independent() -> None:
    text = (DOCS / "CURRENT_RUNTIME.md").read_text(encoding="utf-8")

    assert "source-level runtime contract" in text
    assert "CURRENT_RUNTIME_2026-09-04" not in text
    assert "V1_FREEZE_2026-09-04" not in text


def test_document_references_resolve() -> None:
    files = [
        ROOT / "README.md",
        ROOT / "PLAN.md",
        ROOT / "TOOL_GUIDE.md",
        ROOT / "MCP_PROVIDER_STANDARD.md",
        *sorted(DOCS.rglob("*.md")),
        *sorted((ROOT / "specs").glob("*.md")),
    ]
    if (ROOT / "AGENTS.md").is_file():
        files.append(ROOT / "AGENTS.md")

    missing: list[tuple[str, str]] = []
    for source in files:
        text = source.read_text(encoding="utf-8")
        for reference in REFERENCE_PATTERN.findall(text):
            if reference in GENERATED_REFERENCES or "<" in reference or ">" in reference:
                continue

            if not reference_resolves(source, reference, ROOT):
                missing.append((str(source.relative_to(ROOT)), reference))

    assert missing == []


def test_absolute_host_references_do_not_break_resolution(tmp_path: Path) -> None:
    source = tmp_path / "docs" / "history" / "deployment_fingerprint.md"
    source.parent.mkdir(parents=True)
    source.write_text(
        "Historical evidence: `/home/deployer/docker-all/docker-compose.yml`\n",
        encoding="utf-8",
    )

    absolute_references = (
        "/home/deployer/docker-all/docker-compose.yml",
        "C:\\deploy\\docker-all\\docker-compose.yml",
        "C:/deploy/docker-all/docker-compose.yml",
        "~/deploy/docker-compose.yml",
    )
    for reference in absolute_references:
        assert reference_resolves(source, reference, tmp_path), reference

    assert not reference_resolves(source, "docs/missing/docker-compose.yml", tmp_path)


def test_illustrative_yaml_states_that_runtime_does_not_load_it() -> None:
    text = (ROOT / "config" / "cyberbrain.example.yaml").read_text(encoding="utf-8")

    assert "runtime does NOT load this YAML file" in text


def test_level8_current_guidance_includes_m7_and_v2_runbook() -> None:
    docs_index = (DOCS / "README.md").read_text(encoding="utf-8")
    plan = (ROOT / "PLAN.md").read_text(encoding="utf-8")

    assert "V2_MIGRATION_RUNBOOK.md" in docs_index
    assert "MEMORY_LIFECYCLE.md" in docs_index
    assert "V2_MIGRATION_RUNBOOK.md" in plan
    assert (ROOT / "specs" / "MEMORY_LIFECYCLE.md").exists()


def test_current_guidance_does_not_embed_private_deployment_paths() -> None:
    files = [
        ROOT / "README.md",
        ROOT / "PLAN.md",
        ROOT / "TOOL_GUIDE.md",
        *sorted(DOCS.glob("*.md")),
        *sorted((ROOT / "specs").glob("*.md")),
        ROOT / "config" / "docker-compose.v2-canary.example.yml",
    ]
    if (ROOT / "AGENTS.md").is_file():
        files.append(ROOT / "AGENTS.md")
    forbidden = ("/home/dinhtc", "/mnt/pc-dev", "docker-all_default")

    leaked: list[tuple[str, str]] = []
    for source in files:
        text = source.read_text(encoding="utf-8")
        for marker in forbidden:
            if marker in text:
                leaked.append((str(source.relative_to(ROOT)), marker))

    assert leaked == []


def test_active_cognition_runtime_contract_is_current() -> None:
    runtime_spec = ROOT / "specs" / "COGNITIVE_RUNTIME_PATH.md"
    assert runtime_spec.exists()
    text = runtime_spec.read_text(encoding="utf-8")
    assert "M3 Salience" in text
    assert "M4" in text and "M5" in text and "M6" in text and "M7" in text
    assert "no automatic full-corpus suppression sweep" in text
    current = (DOCS / "CURRENT_RUNTIME.md").read_text(encoding="utf-8")
    assert "actively wires M3–M7" in current
    assert "M7 Memory Lifecycle is active event-by-event" in current
