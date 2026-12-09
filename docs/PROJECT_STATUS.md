# Project Status

Snapshot: 2026-12-09 (latest), Asia/Saigon. Earlier dated snapshots are retained below.
This is dated evidence, not a live status endpoint.
Use runtime health/readiness probes and the published GitHub release when making operational decisions.

## 2026-12-09 Snapshot

- Current release shipped and deployed (see the GitHub Releases page for the tag): OAuth 2.1 + PKCE connector support (off by default), Dream crash-resume stage checkpoints, and the embedding drift guard with staged re-embedding tooling.
- Live deployment runs a single CyberBrain image across the API, Dream worker, Dream scheduler, route service, and reasoner; `/health` and `/ready` return 200; OAuth metadata is 404 because the feature is disabled there.
- Dream reasoning had been dead since 2026-11-26: the mounted 9router credential was invalid, the route models pointed at a provider without active credentials, and the local fallback model had never been pulled. A dedicated key was issued through the 9router API, routes were repointed to verified models, the fallback model was pulled, and a canary job completed end to end.
- Backup coverage now exists: a manifest-verified bundle (two canonical collection snapshots plus operational SQLite state), nightly at 02:17 host time, 7-day local retention, best-effort off-host copy. Restore was rehearsed on an isolated Qdrant instance; 15 seconds and exact count convergence.
- The two leftover `*_v2_stage` collections were snapshotted and retired, so the deployment again holds exactly the two canonical collections.
- Reason-inbox retirement ran for provably final runs: 1,343 retired with tombstones, 9,188 stale task rows removed. Non-finalizable runs remain inspectable by design.
- Re-dream of the 118 dead-letter sessions (2,044 Episodes) is running in bounded waves with an automatic stop on regression; counts converge in the deployment log.
- Suite on Linux: CI is the acceptance runner for this tag (Ruff, full tests, package build, version authority, Compose validation, image build); Windows-only local runs cannot execute the POSIX advisory-lock tests.

## 2026-12-03 Snapshot

- Recall-scope defect fixed: scope is now bounded by the caller's authority grant instead of the trusted identity. Under the shipped single_owner + `CYBERBRAIN_TRUSTED_AGENT_ID` configuration, `memory_search` had returned `validation_error: salience candidates must share one authorized scope` for every query because recalled rows legitimately mix attribution labels.
- Correctness batch: idempotent prediction retries survive the wall-clock bound; a capped Dream requeue no longer dead-ends a session or consumes a nightly slot; Evolution fails closed when active-version uniqueness cannot be proven; working-memory snapshots expire and stay bounded; self-model metadata revisions are found beyond the first 100 active rows; the M6 constructor defaults to human review.
- Security and contract batch: prediction read tools are billed for their real two-source scan, quota exhaustion is reported as `rate_limited` (retryable) instead of a configuration fault, placeholder detection is anchored to whole credential values, the unauthenticated readiness probe is cached, compatibility aliases are documented as compact, and `extensions.embedding_truncated` is documented in both schema specs.
- Operations batch: the compose template no longer re-enables M6 auto-accept, Dream scheduler knobs are typed `Settings` fields with fail-fast validation, and Dream review provenance is bound to the authenticated caller instead of a free-text label.
- Release state: the two release tags before the current one exist, but their Release workflow runs failed on the documentation gate (absolute host paths in historical deployment evidence were treated as repo-relative references) and created no GitHub Release. The branch had also stayed 12 commits ahead of `origin/main`, so CI never ran on that work.
- The current release also fixes the docs gate, gates release tags in CI, requires a tagged commit to be an ancestor of `origin/main`, fixes the integration dream-worker loopback bind, and unifies the Qdrant credential variable.
- Suite: 1013 passed, 1 skipped on Linux (deployment venv); ruff clean.
- Runtime: all five services run the single current image; `/health` and `/ready` both 200.


## Source, Release & Runtime Identity

| Layer | Observed state |
| --- | --- |
| Source package | Version authority is `cyberbrain/_version.py`; build metadata, CI, and tags derive from it |
| Working checkout | Current release live; tree clean, `main` pushed to `origin/main` |
| Latest public release | See the repository's GitHub Releases page; do not trust a version literal copied into docs |
| Production corpus | Validated schema-V2 cutover complete; V2 stage tooling remains canonical for future migrations |
| Cognitive path | M3–M7 wired on the normal authenticated recall/store path; M6 fail-closed, M7 event-driven |

Source acceptance, deployment acceptance, and longitudinal live evaluation are separate.
See [Source Acceptance](SOURCE_ACCEPTANCE.md) and [Live Evaluation](LIVE_EVALUATION.md).

## Implemented Source Contract

| Area | Current behavior / boundary |
| --- | --- |
| Authority | `single_owner` default; broader modes require authenticated registry plus complete quotas |
| Recall | Vector default; explicit `literal`/`hybrid` Knowledge opt-ins; compact-first response projection |
| Exact fetch | Scope-safe `knowledge_get` / `memory_get` with indistinguishable absent/out-of-scope behavior |
| Dreaming | Evidence-grounded; MCP-first claim window, then ordered deployer-configured LLM routes |
| Salience (M3) | Active after authorized prefetch; reorders only, never widens eligibility |
| Concepts (M4) | Bounded discovery/stability observation; durable promotion reviewed separately |
| Working Memory (M5) | Transient scope/session/task state; process-memory only, no public tool |
| Self-Model (M6) | Fail-closed until trusted readiness (≥20 resolved outcomes, ≥3 sessions, ≥3 topics, complete scan) |
| Lifecycle (M7) | Reversible event-driven suppression; no bulk sweep, no hard delete |
| Relations | Strict typed assertions with review gates; caller/Dream expansion explicit opt-in |
| Compatibility | Legacy aliases adapt into canonical services; no second business-logic path |

## Remaining Operational Work (F0–F4)

C1–C5 are source-complete. What remains is intentionally operational and evidence-driven:

1. **F0 — Production convergence:** verify the exact deployed source/image fingerprint, provider catalog/contract fingerprint, service health/restarts, backup coverage, and rollback target. A provider version response alone is not an image fingerprint.
2. **F1 — Closed-loop live adoption:** verify supported integrations actually invoke the prospective pre-action/outcome seam. Genuine trusted Prediction/Outcome evidence must grow naturally; the M6 floor above stays in force.
3. **F2 — Dream review debt burn-down: DONE 2026-11-15.** The backlog was fully drained by manual burn-down after the current-release deploy (queue pending 0, processed 1,365, audit decisions 5,371); the first nightly run on the current release (2026-11-15 23:50 UTC) fired clean and enqueued 0 sessions because none were pending. What remains unproven is throughput at the cap of 5 sessions per night with live jobs — verify after a night with new sessions. Throughput must meet/exceed inflow without mass approval or lowered gates.
4. **F3 — Longitudinal effectiveness:** evaluate M6 calibration/self-model usefulness, M7 false-suppression/reactivation precision, Dream write yield/false promotion, retrieval latency/reliability, typed-relation usefulness, provider reliability, and resource safety on real work. Calendar age alone never passes a gate.
5. **F4 — Product/operations closure:** verify supported clients refresh the current provider catalog, rehearse coordinated backup/restore and rollback, keep documentation/evidence minimal, and close any reproducible deployment or recovery defect.

Global Workspace or additional broad cognitive architecture is not a completion requirement. Add new reasoning architecture only when live evidence identifies a concrete gap that the current Working Memory, typed relations, and bounded reasoning cannot satisfy within acceptable token/latency/complexity budgets.

## Documentation Scope

Current guides are reconciled against the source on 2026-12-03. The [documentation index](README.md)
provides task-oriented navigation; [Source Acceptance](SOURCE_ACCEPTANCE.md) defines the source gate
and [Live Evaluation](LIVE_EVALUATION.md) defines post-deployment review. Historical snapshots in
[history/](history/README.md) retain past behavior and are non-normative.
