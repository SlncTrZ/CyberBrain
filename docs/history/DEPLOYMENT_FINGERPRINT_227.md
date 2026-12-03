# CyberBrain Deployment Fingerprint — .227

> Historical operational record: measured deployment snapshot, not source guidance.
> Earlier measurements are retained below; re-measure before relying on this record.

## Measured 2026-10-27 22:45 ICT — v0.4.0 release rollout & canonical cutover

| Field | Measured value |
| --- | --- |
| Release commit / tag | `d79dbe0` / annotated `v0.4.0` |
| Application image | `cyberbrain:0.4.0` (SemVer release tag) |
| Canonical Collections | `cyberbrain_knowledge` (5,787 points), `cyberbrain_episodic` (7,277 points) — fully cut over from `_v2_stage` |
| Image refs | All 5 CyberBrain services pinned to `cyberbrain:0.4.0`; prior `cyberbrain:git-84c3308` retained |
| Deployment Compose SHA256 | Verified host docker-compose.yml |
| Pre-rollout verification | Local 887 passed + Ruff clean 100%; Zero-compromise audit passed |
| Rollout | Writers quiesced, canonical collections cut over, services recreated with `cyberbrain:0.4.0`, all 5 healthy; provider reports 0.4.0, /ready 200 |
| Recovery bundle (F0) | `/home/dinhtc/docker-all/cyberbrain-rollouts/20261026-040915` (5 files, SHA-256 verified, SQLite ok) |
| Post-rollout achievements | 110 blocked candidates rescued; 17 dead-letter jobs requeued and processed; Knowledge Graph autolinked with 803 active records (69.3% active base); 34 prospective prediction/outcome samples verified (Calibration: active, 2 self-model hypotheses persisted); Zero-touch policy enforced |
| Rollback | Prior stage collections (`cyberbrain_knowledge_v2_stage`, `cyberbrain_episodic_v2_stage`) + `/home/dinhtc/docker-all/docker-compose.yml.bak-pre-canonical-cutover` retained |

---

## Measured 2026-10-10 11:00 ICT — v0.3.1 rollout

| Field | Measured value |
| --- | --- |
| Release commit / tag | `84c3308` / annotated `v0.3.1` (both verified on origin) |
| Application image | `cyberbrain:git-84c3308` (pristine `git archive 84c3308`; wheel `cyberbrain-0.3.1`) |
| Image refs | All 5 CyberBrain services pinned to the new tag; `cyberbrain:git-1648855` retained |
| Deployment Compose SHA256 | `94da45eca81091535678a4965245ebce70a4b381491c926d74da994c41402e3d` |
| Pre-rollout verification | Local 873 passed + Ruff; live matrix (search/get/timeline/pending/status/reviews) green; queue 675 processed / 25 failed (no new failures); no server-side defect found |
| Rollout | Writers quiesced, services recreated, all 5 healthy; provider reports 0.3.1, contract hash unchanged |
| Post-rollout census | 5577 records / 5577 eligible / 0 missing / 0 assertions |
| Rollback | Prior image + `/tmp/docker-compose.bak-0.3.0` retained on the host |

No contract, schema, or collection change. Version-only release carrying the gate control from the previous window.

---

## Measured 2026-10-10 10:50 ICT — gate rollout (min evidence 2 + paraphrase merge)

| Field | Measured value |
| --- | --- |
| Deployed source commit | `1648855` (`fix(dreaming): require 2 evidences and merge paraphrase near-duplicates`) |
| Application image | `cyberbrain:git-1648855` (built from pristine `git archive 1648855`; wheel `cyberbrain-0.3.0`) |
| Image refs | All 5 CyberBrain services pinned to the new tag; previous image `cyberbrain:git-e3a7a7c45b33` retained |
| Deployment Compose SHA256 | `57df285c609bbca674c62045ab4a64715610d3aa217dcd152fcba23887184431` |
| Build incident | First build used the stale `cyberbrain-build` snapshot (`_version.py` 0.2.1); image deleted before rollout, rebuilt from commit export, gate policy verified inside the new image |
| Rollout | Writers quiesced, services recreated, all 5 healthy; `/ready` 200; contract unchanged (0.3.0, same hash) |
| Post-rollout census | 5576 records / 5576 eligible / 0 missing / 0 assertions (hash differs from pre-window only by recall-access metadata) |
| Post-rollout smoke | Authenticated `help` + `knowledge_search` PASS with active M3–M7 |
| Rollback | Prior image + `/tmp/docker-compose.bak-20261010` retained on the host |

Gate behavior change (no contract change): single-evidence candidates now REJECT with
`insufficient_evidence_count`; paraphrase near-duplicates (Jaccard ≥ 0.72, same
type/class/context/partitions) merge like exact duplicates. Full source suite green
before rollout. No snapshot restore drilled.

---

## Measured 2026-10-10 10:35 ICT — F0 backup closure + relation verification

| Field | Measured value |
| --- | --- |
| Host | `TCDserver` / `192.168.1.227` |
| Deployed source commit | `e3a7a7c45b33f82b6518c0602abbbc95f34f750e` (unchanged; HEAD adds docs-only commits, zero `.py` drift) |
| Application image | `cyberbrain:git-e3a7a7c45b33`, healthy, restarts 0 before window |
| Maintenance window | Writers quiesced (`cyberbrain`, `dream-worker`, `dream-scheduler` stopped); router/reasoner left running |
| Relation census (live, pre-checkpoint) | 5576 records / 5576 eligible / 0 missing / 0 assertions; source hash `e6ceb57a3b14bd76cfdc50efbb4b4ed991c336f6927ad67d38fa3b6515bcc2e8` |
| Relation canary (seed `cc93da61`) | 0 paths, 4 storage calls, 83 estimated tokens, no truncation — availability proven, graph empty |
| Caller relation flag / worker Dream relation flag | Enabled / enabled (runtime env verified inside both containers) |
| Checkpoint bundle | `~/docker-all/cyberbrain-rollouts/20261010-033000-UTC` via operator `checkpoint --writers-quiesced` |
| Bundle contents | 2 Qdrant snapshots + 3 operational SQLite + snapshot manifest + relation census + checksum file |
| Bundle verification | 7/7 SHA256 match; `quick_check=ok` on all three SQLite copies |
| Post-window restart | All 5 CyberBrain containers healthy; `/ready` 200; fresh scheduler heartbeat |
| Window side effects | One Pi `memory_store` `transport_failure` during restart (expected); opencode client bridge dropped cyberbrain tool mapping client-side (gateway healthy, other providers unaffected) |
| Ops fixes | Removed stale root-owned empty bundle dir; `backups/` + scheduler heartbeat now `dinhtc`-readable; `/tmp` operator secrets removed |
| Review backlog at window | 3412 pending (`review` decisions w/o resolution), oldest 2026-09-12; 602 triaged (235 approved / 367 rejected) |
| Queue at window | 674 processed / 25 failed (14 `as_of` future, 7 relation-seed, rest singular); reason tasks 5277 completed / 120 pending |
| Prediction evidence | 1 resolved prediction total; M6 floor still far (F1 open) |
| Rollback | Prior image `cyberbrain:git-9313893582e2` retained; no snapshot restore drilled (would erase post-window work) |

No source, image, flag, or contract change in this window. No assertions proposed or accepted.
Day-30/day-60 usefulness remains outside source acceptance.

---

## Measured 2026-10-05 20:23 ICT — v0.3.0 F0 convergence audit

| Field | Measured value |
| --- | --- |
| Host | `TCDserver` / `192.168.1.227` |
| Deployed source commit | `e3a7a7c45b33f82b6518c0602abbbc95f34f750e` |
| Application image | `cyberbrain:git-e3a7a7c45b33` (also locally tagged `cyberbrain:0.3.0`) |
| Image ID | `sha256:e2f23dea1df3b70a26a4e00847115f0ef6dc9d946e06296363063f00cf3bf983` |
| Deployment Compose SHA256 | `d61533d1568bb7d27f61ea1cfc27cca927b0d2c2ca0fc7f1523e439f24ec1bb2` |
| Source equality | 145/145 Python files match the release commit in each of five application containers |
| API / worker / scheduler / router / reasoner | All healthy; restart count 0 |
| Health / readiness / unauthenticated MCP | HTTP 200 / 200 / 401 |
| Provider contract | version 0.3.0, schema 2, 22 canonical + 5 aliases |
| Provider contract hash | `cae1abe4e5554f3dc6e46494ce08bbb60dd8d8ec743a66d03aa3a5d180ca3107` |
| Gateway extension state | 4 configured / 4 ready; global catalog fingerprint `e3aef4ad249b4bb7` |
| Runtime policy | single-owner, auth required, trusted `coding-agents`, vector default, caller relations enabled, Dream relations disabled |
| Canonical collections | exactly `cyberbrain_knowledge_v2_stage` and `cyberbrain_episodic_v2_stage` |
| Knowledge / Episodic points | 5436 / 1633; both green, optimizer ok |
| Current-release Qdrant snapshots | both collections retained immediately before app startup |
| Live operational SQLite | queue/audit/reason-task DBs all `quick_check=ok`; quotas DB absent because no limits configured |
| Previous binary rollback image | `cyberbrain:git-9313893582e2`, retained and source-verified |
| Recovery convergence | **PARTIAL** — no matching 2026-10-05 operational SQLite backup bundle/manifest found |

The running image is source-identical to the release commit. `/ready` exercises both canonical
collections plus the embedding runtime, so the readiness 200 establishes dependency availability
rather than liveness only. Qdrant API-key enforcement remains fail-closed; no credential values were
read or recorded.

Two Qdrant snapshots were created seconds before the current application start, but a targeted host
search found no same-rollout copies of the three operational SQLite files and no corresponding
CyberBrain backup manifest. The last complete coherent bundle found is the verified 2026-09-30
predeployment bundle; all five manifest files still match checksums and all three SQLite copies pass
`PRAGMA quick_check`. That older bundle is a disaster-recovery point, not a current-release state
rollback point.

The previous production image `cyberbrain:git-9313893582e2` remains available and its 140 Python-file
manifest exactly matches commit `9313893582e25347d2b30d52fc7cfd2d4d500256`. Operational SQLite DDL
is unchanged between that commit and the current release, supporting binary rollback compatibility,
but this does not replace a coherent current-state backup. Closing F0 requires an explicitly
authorized, quiesced current backup bundle containing both Qdrant snapshots plus every existing
operational SQLite database and checksum manifest. No backup creation or restore was executed during
this read-only audit.

---

## Measured 2026-10-02 — runtime-derived help reference

| Field | Measured value |
| --- | --- |
| Deployed source commit | 9313893582e25347d2b30d52fc7cfd2d4d500256 |
| Image tag | cyberbrain:git-9313893582e2 |
| Image ID | sha256:1b61c84659bce1d4d028ca248eb1082c8b165f465da973aa21c876c873d25a87 |
| Deployment completed (UTC) | 2026-10-02T08:01:50.859332+00:00 |
| Deployment Compose SHA256 | 9dd447e9d8a4ad8a4bb48aafbc5a318d88ad9a3980e0c73fcaab65112659e696 |
| Source equality | 140/140 Python files and TOOL_GUIDE.md SHA256 match in each of five containers |
| API / worker / scheduler / router / reasoner | All healthy; restart count 0 at rollout acceptance |
| Health / readiness / unauthenticated MCP | HTTP 200 / 200 / 401 |
| Authenticated provider catalog | 27 tools; all names retained |
| Direct authenticated help | PASS; 47976 UTF-8 bytes, runtime parameter tables, examples and recovery guide |
| Provider contract hash | b49ee7905d9d7ffc66a2aca0d0573252adf44aa0b57220c186a652a2fa4b6b1b |
| Gateway authenticated help | PASS, untruncated; same contract hash |
| Gateway configured / ready providers | 1 / 1 after graceful process recovery |
| Gateway manifest catalog | Existing 24 tools retained; three relation names remain outside this manifest |
| Production environment and mounts | Preserved; resolved Compose differs only in five image references |
| Previous rollback image | cyberbrain:git-48429e573009, retained |

Source acceptance and clean-image QA each passed 803 tests with one optional storage gate
skipped. Ruff and diff checks passed. The clean image suite emitted one Starlette test-client
deprecation warning; no test failure. No schema/data migration, relation proposal/review,
credential change, retention sweep or long-term evidence claim is part of this rollout.

The first rollout was reverted by a strict post-rollout preservation check after service
health passed. Final acceptance compares mount contents independently of array order;
the router's two unchanged mounts were returned in a different order. The prior image
remains available. No production snapshot restore was performed.

During provider interruption the gateway advertised zero extension tools despite the
provider being healthy. A graceful restart of the existing gateway process restored one
ready provider and the unchanged 24-tool manifest. Gateway policy, provider configuration
and credentials were not changed. Provider-local authenticated help and subsequent
gateway help both passed. This is recovery evidence, not a proven diagnosis of every
earlier intermittent provider_unavailable response.

The help fingerprint now covers the readable guide and the generated public-schema
reference, rather than the guide file alone. Guide SHA256 and runtime contract hash
therefore intentionally differ. The software/package version authority remains
cyberbrain/_version.py; no release or version bump was performed.

---

## Measured 2026-10-01 18:31 ICT — typed relations slices 5–6

| Field | Measured value |
| --- | --- |
| Implementation commit | bfacb8d6583c91d938aedef8bccb2b1c5bae9b3d |
| Deployed source commit, including catalog guide correction | 48429e5730095a251cbeae04194d0f826b242724 |
| Image tag | cyberbrain:git-48429e573009 |
| Image ID | sha256:21d476d242bec1e46b2be2ecef42bec6ac27833a3d2700d590f2170f2428f0f4 |
| Deployment Compose SHA256 | 92600555dde718ae42bb18869b243d75cd26443051b3ff9880ed42fd9102f694 |
| Package version derived from source authority | 0.2.1 |
| Python source equality / embedded guide equality | 139/139 files and guide SHA256 match in each of five containers |
| API / worker / scheduler / router / reasoner | All healthy, restart count 0 |
| Health / readiness / unauthenticated MCP | HTTP 200 / 200 / 401 |
| Authenticated provider catalog | 27 tools: all 24 existing tools retained, 3 relation tools added |
| Authenticated provider relation canary | 0 paths, 4 physical reads, 83 estimated tokens, no truncation |
| Gateway authenticated help | PASS after read-only provider_unavailable retry |
| Provider contract hash | 0bd0253ce7a5f01b5b5d8c1b421f4c4671d53004da878dcd73c79dcd605bb4fc |
| Caller relation flag / worker Dream relation flag | Enabled / enabled |
| Ordinary Knowledge retrieval mode | vector, preserved |
| Projection census | 5311 canonical Knowledge, 5311 eligible, missing 5311 → 0, assertions 0 |
| Knowledge total / Episodic points | 5312 (including one quarantine) / 1110 |
| Canonical collections present | Exactly two existing V2 stage-named collections |
| Queue snapshot | 495 processed, 2 historical failed jobs |
| Scheduler heartbeat age at measurement | 44.666 seconds; explicit heartbeat check passed |

The rollout changed only the five CyberBrain image references and two relation flags. Authentication,
identity, collection names, embedding settings, ordinary ranking mode and dependency services were
preserved. No assertions were inferred, proposed or accepted in production.

Before projection writes, canonical writers were stopped. Protected verified snapshots cover both
collections and all three existing operational SQLite files. The initial host-side metadata write
was denied by backup-directory permissions; old services resumed safely, metadata was subsequently
written through the operator container, and the unchanged canonical source hash was required
before application. API and worker exited cleanly; the waiting scheduler needed force-stop after
the 45-second timeout. All three SQLite quick checks passed and its post-upgrade heartbeat is fresh.

Canonical source hash before/after projection application:
`2c98a9d23622ffb5dd80450ac2095744d1043f7bd578a5d953370d4e63749d70`.
Independent complete-corpus payload/vector fingerprints, excluding only the disposable projection,
also matched before/after:

- Knowledge: `61b2381a97c370483308219d83c9ecff04e4cc5168e2411108007caf4307953f`.
- Episodic: `c02c3d114976563a47b20627a95b33e1f6568bde69f4aebb9b76dbc29f9e745c`.

The protected checkpoint and previous image are retained. Real isolated Qdrant exercised snapshot
restore/reapply and exact vector/payload preservation; no production snapshot rollback drill is
claimed. Feature rollback restores the prior image/flags while retaining subsequent canonical
work. Snapshot restore after writers resume requires separate authority because it can erase work.

Source acceptance: 799 default tests passed, one optional gate skipped in that run; the expanded
real isolated storage gate separately passed. Ruff/diff checks, wheel/sdist privacy and both
Docker builds passed. The final controlled 10-iteration benchmark matches the deployed Python
source hash; see [controlled benchmark](../benchmarks/RELATIONS_CONTROLLED.md). Synthetic
known-seed path correctness is separate from trained embedding accuracy and external competitors.

Provider-local tools are available and authenticated calls were verified. The current ChatGPT
connector session still advertises its previously discovered tool list; availability of the
three new names through a refreshed gateway/client catalog was not verified in this session.
Existing gateway help continued to work.

Zero production assertions means the canary demonstrates availability, not positive-path quality
or long-term usefulness. Day-30/day-60 evidence remains outside source acceptance.

---

## Measured 2026-09-30 17:04 ICT

| Field | Measured value |
| --- | --- |
| Source commit | 1f15ee6fc08d6243ba1cddb3d380a9e9a45f10ad |
| Image tag | cyberbrain:git-1f15ee6fc08d |
| Image ID | sha256:c8aa573ce1fd54bd3e0ceee2392eebfae9ac280abe2dc624f737b27bc45f1da5 |
| Deployment Compose SHA256 | 58d97c7bcdca0b83bc11bd7c033c1f5dce253f5bbc0258dda3ac4f39d1e0b54f |
| Package version derived from source authority | 0.2.1 |
| Python source equality | 127/127 files in each of five containers |
| API / worker / scheduler / router / reasoner | All healthy |
| Health / readiness | HTTP 200 / 200 |
| Unauthenticated MCP | HTTP 401 |
| Gateway authenticated help | PASS after read-only retry |
| Provider contract hash | 7d7e80e04eed4e5e8512ea8ffdc0afde8db763dd6cad7afa364c8a32884b38fd |
| Knowledge / Episodic points | 5311 / 1110 |
| Canonical collections present | Exactly two, existing V2 stage-named collections |
| Queue after operational schema upgrade | 443 processed, 2 failed historical jobs |
| Scheduler heartbeat | Fresh waiting; completed-run evidence not yet present |

The rollout used the already validated image with an immutable source-commit tag. It changed
only five CyberBrain services and added the scheduler heartbeat healthcheck. Existing auth,
trusted identity, default mode, cognition flags, collection names and dependency services were
preserved. No broader-mode configuration, review resolution or semantic migration occurred.
Before quiesced upgrade, both Qdrant collections and all three existing operational SQLite
files were backed up with verified checksums. Previous image and Compose were retained;
production rollback was not executed or drilled.

The live evaluation window starts with this actual rollout. Day-30/day-60 observations are
separate from source acceptance and do not become proof merely because calendar time elapsed.
Read-only smoke checks establish deployment availability, not long-term learning usefulness.

---

## Earlier deployment measurement

# CyberBrain Deployment Fingerprint — .227

> Historical operational record (measured snapshot, not current guidance).
> Purpose: make **drift detectable**. The authoritative deployment configuration and
> compose file live on the deployment host and are not tracked in this repository, so
> this file records what was actually measured instead of duplicating a file that would
> silently rot. Re-measure before relying on any value here.

## Scope

CyberBrain services on the Linux/Docker host `192.168.1.227` (`dinhtc@192.168.1.227`).
The host compose file also manages unrelated infrastructure (Qdrant, Ollama, nginx,
n8n, 9router, …); those services are out of scope for this record.

## Measured 2026-09-11 (Asia/Ho_Chi_Minh)

```text
deployment compose sha256      4e2f1ec649f1fa278dcdeccfc4a8765f75b10092f95b02dd5abb9461f16e0200
compose path                   /home/dinhtc/docker-all/docker-compose.yml
application image              cyberbrain:0.2.1
application image id           sha256:e6e03ff84c0b5c070ce6103c2632d2dc33bd88a1708ca5000e04dd5416d4df5b
application image created      2026-09-09T11:14:56+07:00
source authority               cyberbrain/_version.py = 0.2.1
deployed source                cyberbrain/ package byte-identical to repository commit 3e04ee6
                               (121/121 files matched by sha256)
build context                  /home/dinhtc/docker-all/cyberbrain-build
                               (refreshed to the recorded source; the previous stale
                               v0.1.7 copy was renamed aside, not deleted)
```

Containers (all `restart: unless-stopped`, restart count 0):

```text
cyberbrain                        Up, healthy
cyberbrain-dream-worker           Up, healthy
cyberbrain-dream-scheduler        Up
cyberbrain-dream-reasoner-router  Up, healthy
cyberbrain-reasoner               Up, healthy
```

Storage:

```text
live Knowledge collection      cyberbrain_knowledge_v2_stage   points 4937
live Episodic collection       cyberbrain_episodic_v2_stage    points 195
collections present            2
```

Runtime environment invariants (values, not secrets):

```text
CYBERBRAIN_REQUIRE_AUTH=true
CYBERBRAIN_TRUSTED_AGENT_ID=coding-agents
CYBERBRAIN_COGNITION_M3_M7_ENABLED=true
CYBERBRAIN_COGNITION_M6_AUTO_ACCEPT_ENABLED=true
CYBERBRAIN_COGNITION_M7_ACTUATION_ENABLED=true
CYBERBRAIN_EMBEDDING_VERSION=nomic-embed-text@v1
CYBERBRAIN_KNOWLEDGE_SEARCH_SCORE_THRESHOLD=0.55
```

Dependency images:

```text
qdrant    qdrant/qdrant:latest    sha256:057ee3a8da769fe7310dd3537b4dc7583bf87a95ce8ac43c0af5a46bc580d1fc
ollama    ollama/ollama:latest    sha256:b88c73ace3e115f8ec53dc8761ae1c0aabfa675406e3681786b98757ce050f42
```

Provider contract as served:

```text
provider_version          0.2.1
protocol_version          mcp-streamable-http
contract_version          1
schema_version            2
contract_hash             965ce2f9e5039338f57863eab461d0e1b8f1ceec3e3b7e3b65a8c52ea83e9b34
unauthenticated /mcp      rejected (authentication required)
```

## Re-measuring

```bash
ssh dinhtc@192.168.1.227 "sha256sum /home/dinhtc/docker-all/docker-compose.yml"
ssh dinhtc@192.168.1.227 "docker inspect cyberbrain:0.2.1 --format '{{.Id}}'"
ssh dinhtc@192.168.1.227 "docker ps --filter name=cyberbrain --format '{{.Names}}|{{.Image}}|{{.Status}}'"
ssh dinhtc@192.168.1.227 "docker exec cyberbrain sh -c 'env' | grep -E 'CYBERBRAIN_(REQUIRE_AUTH|TRUSTED_AGENT_ID|COGNITION|EMBEDDING_VERSION)' | sort"
```

Deployed-source equality can be re-measured without trusting this record:

```bash
# per-file sha256 of cyberbrain/*.py inside the container
ssh dinhtc@192.168.1.227 "docker exec cyberbrain sh -c 'cd /app && find cyberbrain -name \"*.py\" | sort | xargs sha256sum'"
# compare against the same computation in a clean checkout of the recorded commit
git -c core.autocrlf=false archive <commit> | tar -tzf - > /dev/null   # export, then hash-compare
```

## Drift policy

A mismatch between this record and the host is **information, not a defect to paper
over**. Re-measure, identify which change was intended, and update this record in the
same change that alters the deployment. Never edit this file to match an unexplained
runtime state, and never treat it as the source of truth for the host configuration.

## 2026-10-31 — Dream scheduler rework (dreamfix image)

- Change: `queue.requeue_processed()` + `CYBERBRAIN_DREAM_SCHEDULER_MAX_JOBS` (default 5) + `evidence_ids` filter in session/worker. Source recorded in commit `0a39c43` (2026-11-14, "feat(dreaming): requeue processed sessions and cap scheduler jobs").
- Image: `cyberbrain:0.4.0-dreamfix-20261031`, Id `sha256:1c208ce9b7d791c011cf831e706b1c7a17795ad9eb106d298e9dc924c8a8adfb`, Created 2026-10-31T10:27:09+07:00. Running on `cyberbrain-dream-scheduler` and `cyberbrain-dream-worker` (verified 2026-11-14); main `cyberbrain` / reasoner / reasoner-router remain on `cyberbrain:0.4.0`.
- Host compose (`/home/dinhtc/docker-all/docker-compose.yml`) references `cyberbrain:0.4.0-dreamfix-20261031` at lines 230, 264.
- Qdrant: running `qdrant/qdrant:1.20.1` (verified 2026-11-14 via API `/`, container recreated 2026-11-13 19:32Z). Repo compose pin updated v1.19.0 -> v1.20.1 and host compose `latest` -> `v1.20.1` in this change; no downgrade was performed.

## 2026-11-15 — v0.4.1 deploy + F2 manual burn-down (Amara approved option B)

- Release: `_version.py` 0.4.0 -> 0.4.1, commit `f7d7dc2`, annotated tag `v0.4.1` (not pushed). Fix-all commits `0a39c43`..`04d9f0f` verified 960 passed, 1 skipped, ruff clean.
- Image: `cyberbrain:0.4.1`, Id `sha256:f3115873528986c6b6459179c14026362e8ce47f0d5b40a380cd01b8eea44a20`, built 2026-11-15 16:33 +07 from the tagged commit; container self-reports `0.4.1`. Single image now runs all 5 services — the dreamfix split (P0#1 drift) is closed.
- Host compose (`/home/dinhtc/docker-all/docker-compose.yml`, backup `docker-compose.yml.bak-20261115-0.4.1`): image pins `0.4.0` -> `0.4.1` (lines 112, 161, 193) and `0.4.0-dreamfix-20261031` -> `0.4.1` (lines 230, 264); `CYBERBRAIN_DREAM_SCHEDULER_MAX_JOBS` 1 -> 5 (line 246) — compose had pinned 1, overriding the new code default of 5. `docker compose config -q` OK; all 5 services recreated, healthy, `/health` ok, `/ready` 200. Qdrant untouched.
- F2 burn-down: backlog at deploy 134 sessions / 1,672 points (scheduler run 2026-11-14 23:50 UTC). Manual `--once` runs enqueued everything: 5 + 20 + 109 (cap via `CYBERBRAIN_DREAM_SCHEDULER_MAX_JOBS` env override on `docker exec`); queue at ~16:44 +07: pending 127, processing 1, processed 1,237, failed 1 (pre-existing). Worker pace ~1 job / 1.25 min after warmup; full drain ETA ~3 h from enqueue.

## 2026-11-16 — v0.4.2 deploy + 6-gap fix (Amara approved fix-all-6, re-audit 2026-11-16)

- Release: `_version.py` 0.4.1 -> 0.4.2, commit `ef3437c`, annotated tag `v0.4.2`. Gap fixes committed: `3e049ca` (salience per-row scope dimensions) + `d31f46b` (spec numbers + status refresh). Suite 963 passed, 1 skipped, ruff clean.
- Image: `cyberbrain:0.4.2`, Id `sha256:e454b9b64659cefcbcf79ea9f1c202bb2b3b06c0f65933ccd2f8a2e1aeca42f9`, built 2026-11-16 07:58 +07 from the tagged commit; container self-reports `0.4.2`. Single image runs all 5 services.
- Host compose (`/home/dinhtc/docker-all/docker-compose.yml`, backup `docker-compose.yml.bak-20261116-0.4.2`): image pins `0.4.1` -> `0.4.2` (lines 112, 161, 193, 230, 264); `CYBERBRAIN_COGNITION_M6_AUTO_ACCEPT_ENABLED` true -> false (line 137) — production M6 auto-accept is now OFF, matching the code default. `docker compose config -q` OK; all 5 services recreated, healthy, `/health` ok, `/ready` 200. Queue/audit unchanged by deploy (processed 1,365, failed 1 pre-existing, audit 5,371).
- Tags pushed: `v0.4.1` (-> f7d7dc2) and `v0.4.2` (-> ef3437c) pushed to origin 2026-11-16; branch commits remain local-only (branch ahead of origin/main).
- Rollback rehearsal 2026-11-16 (scratch container, production untouched): bundle `20261026-040915` manifest hashes all OK (5/5 files); SQLite copies open read-only (queue rows + audit 4,602 decisions present); Qdrant snapshots recovered into scratch Qdrant v1.20.1 on port 16333 — knowledge 5,785 / episodic 7,277, matching the Oct 27 fingerprint (5,787 / 7,277, known 2-point knowledge difference). Rollback images retained on host: 0.4.1, 0.4.0, 0.4.0-dreamfix-20261031, 0.3.1. Scratch container + volume removed afterwards.
- Note: production Qdrant container (created 2026-11-14T19:30:04Z) shows StartedAt 2026-11-16T00:48:45Z (07:48:45 +07) — restarted in place during the fix work, cause not established from logs (no panic/OOM lines found); no data loss — collection counts verified 5,967 / 10,667 before and after, queue/audit intact. Compose did not recreate it (image pin unchanged, restarts 0).

## 2026-12-03 - v0.4.3 deploy + recall-scope hotfix + release-gate repair

- Defect: `3e049ca` bounded recall scope by the trusted identity as well as the authority grant. Under the shipped single_owner + `CYBERBRAIN_TRUSTED_AGENT_ID=coding-agents` configuration, `memory_search` returned `validation_error: salience candidates must share one authorized scope` for every query, because predictions stamp `agent` while ordinary stores leave it unset. Verified live with an in-container MCP call before the fix.
- Release: `_version.py` 0.4.2 -> 0.4.3, commit `1853695`, annotated tag `v0.4.3`. Fixes: authority-grant scope bound with subset validation (`31483d8`), docs-gate absolute-host-reference handling (`18cb6b9`), CI tag gate plus release ancestry guard (`d8d116a`), integration compose loopback/Qdrant pin/single credential (`1853695`), status and runbook refresh (`002e060`).
- Branch and release state: the 18 local commits were pushed to origin/main on 2026-12-03; CI is green on main and on the tag; GitHub Release v0.4.3 exists with wheel, sdist and SHA256SUMS. The two preceding release tags still have no GitHub Release object because their runs failed on the docs gate.
- Image: `cyberbrain:0.4.3`, Id `sha256:bd2100911df07e546d06cf8f4f5ca5af779988fc8b7c7d930372e79572ec72dd`, built 2026-12-03 18:43 +07 from the pushed commit; container self-reports 0.4.3. Single image runs all 5 services.
- Host compose (backup `docker-compose.yml.bak-20261203-1844-0.4.3`): image pins 0.4.2 -> 0.4.3 (lines 99, 148, 180, 217, 251). `docker compose config -q` OK; all 5 services recreated, healthy, `/health` 200, `/ready` 200, no error lines in the 10-minute log window.
- Verification: full suite 966 passed, 1 skipped on Linux (deployment venv), ruff clean. Post-deploy MCP probe: `memory_search` and `knowledge_search` both return rows; the pre-deploy probe returned the scope error for `memory_search`.
- Rollback: image `cyberbrain:0.4.2` and the compose backup remain on host; reverting is a pin change plus `docker compose up -d`.

## 2026-12-03 - v0.4.4 deploy (correctness + security batch)

- Release: `_version.py` 0.4.3 -> 0.4.4, commit `f43d2b1`, annotated tag `v0.4.4`; GitHub Release created with wheel, sdist and SHA256SUMS. CI green on main and on the tag.
- Fixes in this release: idempotent prediction retry past the wall-clock bound (`56bb0ee`); Dream requeue cap no longer dead-ends a session or consumes a nightly slot, manual enqueue revives processed jobs (`3f35a07`); self-model metadata revision found outside the first 100 active rows (`2957bcd`); Evolution fails closed when active-version uniqueness cannot be proven (`7ba0bf8`); working-memory snapshots expire on activation and stay bounded (`c9c0efb`); prediction read tools billed their real two-source scan and quota exhaustion reported as `rate_limited`/retryable (`65bd60a`); placeholder detection anchored to the whole credential value (`c824d54`); readiness probe result cached for five seconds (`e8a1f2e`); M6 constructor defaults to human review (`cd782b5`); contracts aligned with shipped behaviour (`c832f4a`).
- Image: `cyberbrain:0.4.4`, Id `sha256:5f9836b980ee88d69b49adc878354a3cf58c8b6d8877e1ea4f60293e1e63e9f0`, built 2026-12-03 21:34 +07 from the pushed commit; container self-reports 0.4.4. Single image runs all 5 services.
- Host compose (backup `docker-compose.yml.bak-20261203-2135-0.4.4`): image pins 0.4.3 -> 0.4.4 (lines 99, 148, 180, 217, 251). `docker compose config -q` OK; all 5 services recreated, healthy, `/health` 200, `/ready` 200.
- Verification: full suite 986 passed, 1 skipped on Linux (deployment venv), ruff clean. Post-deploy MCP probe: `memory_search` and `knowledge_search` return rows.
- Rollback: image `cyberbrain:0.4.3` and the compose backup remain on host; reverting is a pin change plus `docker compose up -d`.

## 2026-12-03 - v0.4.5 deploy (operations + audit-trail batch)

- Release: `_version.py` 0.4.4 -> 0.4.5, commit `58f3e69`, annotated tag `v0.4.5`; GitHub Release created with wheel, sdist and SHA256SUMS. CI green on main and on the tag.
- Fixes: compose template ships M6 auto-accept off with a guard test against fail-closed Settings defaults (`f0d9e0d`); scheduler knobs are typed Settings fields with bounds and HH:MM validation before the wait loop (`8e241d1`); Dream review provenance is bound to the authenticated caller, mismatched labels are rejected before any audit write (`4eb0cf1`).
- Image: `cyberbrain:0.4.5`, Id `sha256:6091c56cc0d5229d028d8ad618496c9c70bf27fe64012da5eaa548fb388aa8b6`, built 2026-12-03 22:42 +07 from the pushed commit; container self-reports 0.4.5. Single image runs all 5 services.
- Host compose (backup `docker-compose.yml.bak-20261203-2242-0.4.5`): image pins 0.4.4 -> 0.4.5 (lines 99, 148, 180, 217, 251). `docker compose config -q` OK; all 5 services recreated, healthy, `/health` 200, `/ready` 200; scheduler logs `dream_scheduler_wait` with `schedule_utc 23:50` read through Settings.
- Verification: full suite 1013 passed, 1 skipped on Linux (deployment venv), ruff clean. Post-deploy MCP probe: `memory_search` and `knowledge_search` return rows.
- Rollback: image `cyberbrain:0.4.4` and the compose backup remain on host; reverting is a pin change plus `docker compose up -d`.
