# CyberBrain MCP Tool Contract v1

CyberBrain complies with the repository integration standard in `../MCP_PROVIDER_STANDARD.md`.

## Canonical provider tools

```text
help
knowledge_search
knowledge_relations
knowledge_relation_propose
knowledge_relation_review
knowledge_get
knowledge_store
knowledge_timeline
memory_search
memory_get
memory_store
prediction_record
prediction_resolve
prediction_observe
prediction_pending
calibration_observe
dream_enqueue
dream_status
dream_reason_claim
dream_reason_submit
dream_reviews
dream_review_resolve
```

Gateway namespacing is an integration concern. A gateway may expose these as `cyberbrain.<tool>` or another configured provider namespace without changing the provider-local contract.

Compatibility aliases may also be exposed for legacy clients:

```text
tech_store
tech_find
ai_memory_read
conversation_save
conversation_recall
```

Aliases are adapters only and do not define a second persistence or business-logic path.

## Agent / cognition responsibility boundary

Normal external agents consume and produce memory through the canonical search/get/store operations. They are not responsible for orchestrating post-storage cognition.

CyberBrain owns normalization/validation, embedding, Knowledge Evolution, the Episodic pending lifecycle, automatic Dream scheduling/processing, evidence and provenance validation, promotion/review, and Knowledge writeback. Advanced/control operations may remain exposed in MCP without becoming mandatory steps in a normal agent workflow.

Prediction Learning is causally different: Prediction evidence must be captured before its outcome is known. Implementations must not synthesize prior predictions retrospectively. A client/runtime may supply a thin pre-action/outcome event bridge when it has a genuine causal event seam.

M3 Salience, M4 Concept Formation, M5 Working Memory, M6 Agent Self-Model, and M7 Memory Lifecycle are active internal cognition contracts and do not add separate provider-local MCP tools. Normal recall/store tools invoke them server-side after authority/eligibility. Working Memory is transient task state; Self-Model persistence is accepted-only through Knowledge Evolution and excluded from ordinary Knowledge recall; Lifecycle suppression/reactivation is metadata-only. All remain downstream of trusted authority and hard candidate eligibility.

## `help`

Read-only, zero side effects. Returns current provider contract/version metadata, capabilities, authentication description, contract hash, and usage guide content. Provider software version derives from `cyberbrain/_version.py`; tool-contract and schema versions are independently governed by `VERSIONING.md`.

## `knowledge_search`

Inputs:

```text
query (required)
domain
topic
entity_type
entity_name
project
status
verification
origin
negative_knowledge
wing            # legacy alias: rewrites domain to the wing value
context_session_id
task_id
view = compact | full
limit
```

Default ordinary-recall scope is `status=active`, `record_class=knowledge`, and `ordinary_recall=true`. Default response view is `compact`. Self-Model hypotheses, migration quarantine, and M7-suppressed Knowledge are therefore excluded from normal semantic recall.

Compact response projection occurs after retrieval/ranking:

- use stored `summary` as `recall_text` when present, truncated to at most 1,200 characters;
- otherwise use at most 1,200 characters of stored `content`;
- omit full `content` and `summary`;
- include `recall_text_source`, original `content_chars`, and `content_omitted=true`;
- preserve score and relevant metadata.

`view=full` returns the complete canonical normalized search row. Response projection must not change storage, embeddings, filtering, ranking, provenance, or evidence semantics.

`view=full` is available to any caller holding the READ grant; that is intentional -- full rows are the caller's own authorized records, and the compact default only bounds incidental payload size, it is not an access boundary. Secret values detected in compact `recall_text` are replaced with `[REDACTED]`.

## `knowledge_get`

Requires one canonical UUID `id`. Returns the full canonical Knowledge row for that exact ID without performing semantic search. The storage query must combine ID eligibility with the caller's effective authorization scope. Missing and out-of-scope IDs return the same not-found shape so exact fetch cannot be used as a cross-scope existence oracle.

## `knowledge_store`

Requires:

```text
content
domain
topic
entity_type
entity_name
```

Optional metadata follows `KNOWLEDGE_SCHEMA.md`.

The legacy shape `content` + `wing` + `topic` is still accepted as a compatibility alias: the server maps `wing` to `domain` and synthesizes the missing `entity_type` / `entity_name`. It is one compatibility path over the same canonical service, not a second write API.

Returns one explicit Knowledge Evolution outcome:

```text
insert_new
no_change
evolve
context_split
reject
```

## `knowledge_timeline`

Requires entity identity selectors sufficient to avoid accidental cross-entity history merges. Returns ordered immutable versions plus explicit status/evolution links.

## `memory_search`

Requires:

```text
query
```

Optional inputs:

```text
session_id
channel
role
agent
project
topic
dream_status
view = compact | full
limit
```

All advertised filters must actually be applied. Ordinary Episodic recall additionally requires `ordinary_recall=true`, so M7-suppressed Episodes remain stored but are excluded from normal semantic recall. Default response view is `compact` and follows the same projection contract as `knowledge_search`. `view=full` returns the complete canonical normalized Episode row.

## `memory_get`

Requires one canonical UUID `id`. Returns the full canonical Episode row for that exact ID without performing semantic search. Storage-side eligibility must enforce the caller's effective episodic scope before payload return. Missing and out-of-scope IDs return the same not-found shape.

## `memory_store`

Requires:

```text
content
session_id
event_time
```

Optional episodic metadata follows `MEMORY_SCHEMA.md`. New ordinary episodes default to `dream_status=pending`. The server-side Dream scheduler owns discovery of eligible quiet pending sessions and automatic queueing; a normal caller does not need to call `dream_enqueue` after `memory_store`.

## Prediction Learning

When one server-configured trusted agent identity is bound after successful MCP authentication, Prediction Learning is narrowed to that agent. Caller-supplied `agent` values cannot substitute another identity: record/observe/pending/calibration operations force the trusted agent, and resolution verifies that the referenced Prediction belongs to it before Outcome persistence. Without trusted identity binding, existing `single_owner` behavior remains unchanged.

`record_prediction` enforces a wall-clock bound on `event_time`: an `event_time` more than 5 minutes in the future (clock-skew allowance) or more than 1 hour in the past is rejected. A prediction must be recorded near real-time; a future or stale timestamp is a retrospective reconstruction, not a prediction.

### `prediction_record`

Requires:

```text
expected_outcome
confidence
session_id
event_time
```

`confidence` is bounded to 0..1 and is the caller's prior confidence, not truth probability. Optional `strategy_tags[]` may declare bounded prospective workflow/strategy labels for later M6 correlational analysis. The record is stored as canonical Episodic evidence before the outcome is known; under trusted-agent binding it is marked `identity_trust=authenticated`.

### `prediction_resolve`

Requires:

```text
prediction_id
observed_outcome
assessment
event_time
```

Allowed assessments are:

```text
confirmed
partially_confirmed
contradicted
indeterminate
```

Outcome identity context is inherited from the referenced Prediction. Prediction error is derived deterministically and remains learning evidence rather than Knowledge truth.

### `prediction_observe`

Read-only bounded aggregate observation over Prediction/Outcome evidence. May filter by session, agent, project, and topic. It must not mutate Episodic Memory or Knowledge.

### `prediction_pending`

Read-only bounded unresolved Prediction worklist for the same identity filters. `may_be_incomplete=true` means callers must not interpret the returned rows as the complete unresolved population.

See `PREDICTION_LEARNING.md`.

## Calibration

### `calibration_observe`

Read-only analysis over resolved Prediction Learning evidence. Below the configured minimum sample count, assessment must remain `insufficient_evidence`. Under trusted agent binding, the observation sample is forcibly narrowed to that agent. Calibration labels describe only the selected sample and may not persist self-beliefs, mutate Knowledge/Memory, or change agent strategy.

See `METACOGNITION_CALIBRATION.md`.

## Dreaming

Canonical Dreaming operations:

```text
dream_enqueue
dream_status
dream_reason_claim
dream_reason_submit
dream_reviews
dream_review_resolve
```

### `dream_enqueue`

Explicitly queues a completed session for Dream processing. This is an advanced/manual override or control path; it is not required after ordinary `memory_store`. Pending Episodes are discovered and queued automatically by the server-side Dream scheduler after the configured quiet period. Optional focal topics may narrow intended consolidation scope.

### `dream_status`

Returns Dream queue/run status for a session. Read-only.

### `dream_reason_claim`

Leases the next pending bounded ReasoningTask to an external MCP consumer during the common run-level claim window. Claiming a task grants no Knowledge write authority.

### `dream_reason_submit`

Submits structured claims for the active lease. Task identity, claim token, confidence bounds, and evidence references must validate before acceptance. Fabricated or out-of-scope evidence IDs fail closed.

### `dream_reviews`

Lists unresolved evidence-gated candidates requiring review.

### `dream_review_resolve`

Records an approve/reject decision with reviewer provenance for one existing review candidate.

- `reviewer` is optional. When the caller is bound to a trusted identity it must name that identity — the single trusted agent, or the authenticated principal under a principal-registry/multi-user deployment. A different value fails closed with a validation error and writes no review record. When omitted, the authenticated identity is recorded.
- A single-owner runtime that binds no trusted identity has no identity to compare against, so the supplied label is recorded unchanged.
- The recorded reviewer is provenance only: it grants no authority, and scope authorization and the review state machine are unchanged.

No Dreaming tool has direct Knowledge write authority. Reasoning results still pass evidence validation, promotion policy, optional review, and Knowledge Evolution before durable Knowledge can change.

### Promotion gate

Promotion is calibrated from production audit data: `promote_threshold` is 0.75 and `review_threshold` is 0.45, with `promotion_confidence = 0.40 * reasoner_confidence + 0.60 * evidence_strength` and `evidence_strength = 0.50 * count + 0.30 * verification + 0.20 * diversity`. A candidate at or above the promote threshold promotes only when it is structurally eligible — at least 3 evidence items, or every evidence item strong-verified (`user_confirmed`, `tested`, `observed`); otherwise it stays in review.

### Scheduler throughput

The nightly Dream scheduler enqueues at most `CYBERBRAIN_DREAM_SCHEDULER_MAX_JOBS` sessions per run (default 5), oldest first; a value below 1 is rejected. The cap is read from the environment at run time.

Dream evidence selection remains causally bounded and focal-topic scoped. The completed session is primary evidence; historical semantic recall is supplementary. Long transcripts must be reduced to bounded local evidence rather than copied wholesale into reasoning prompts. Explicit project mismatches, future leakage, fabricated evidence, and focal-intent violations must fail closed or be rejected before promotion.

See `DREAMING_SPEC.md`, `REASONER_CONTRACT.md`, and `REASONER_MCP_PROVIDER.md`.

## Compatibility aliases

Compatibility recall aliases (`tech_find`, `ai_memory_read`, `conversation_recall`) and `knowledge_timeline` follow the same compact-first projection as canonical `knowledge_search` and `memory_search`. They share the same services, scope enforcement, and projection; only their input shapes stay legacy.

During the schema migration window, canonical and compatibility recall accept legacy V1 rows whose V2-only recall fields are absent. Explicit V2 `record_class` / `ordinary_recall` values remain authoritative, so non-recallable V2 records stay excluded. This is one compatibility path over the canonical services, not a separate V1 API or persistence implementation.

Known legacy behavior bugs are not part of the canonical contract.

## Error semantics

Malformed inputs return structured validation errors. Provider/storage/embedding failures must remain distinguishable from a true successful no-match result. Authentication and authorization failures fail closed according to `SECURITY.md` and `../MCP_PROVIDER_STANDARD.md`.


## Scope and review pagination

All data-bearing MCP tools require a bound caller authority and the corresponding
read/write/review/background operation grant. Canonical search/get/timeline applies
hard effective scope before downstream cognition; durable stores resolve concrete
attribution before embedding/persistence. Compatibility aliases share the same
service enforcement. Caller input cannot assign authenticated/system-derived
identity trust on ordinary writes.

The current single-owner runtime treats unconstrained owner identity dimensions
as optional query selectors; a constrained dimension can only narrow by a true
subset. Scoped callers are denied owner-global Dream and Prediction operations
until durable scope propagation exists. Broader deployment modes remain disabled.

`dream_reviews` accepts optional `cursor` (maximum 1024 characters), alongside
`limit` (1–500). Each returned row includes `review_cursor`; pass the final row's
cursor to obtain the next page. Ordering is creation time, run ID, candidate index.
The endpoint still returns a list, and an exhausted page is empty. Invalid cursors
fail validation. Cursor pagination never resolves or promotes a review.


## Authenticated scope and operational controls

The server-owned principal registry is the identity authority for opt-in broader modes. Tool payloads may narrow advertised contextual selectors, never assign principal authority or authenticated provenance. Required tenant/user or agent scope precedes storage visibility; optional project/session selectors remain within that boundary. Exact fetch and Prediction resolution reject absent and out-of-scope IDs without revealing foreign data.

Dream jobs persist a credential-free authority snapshot. Worker evidence reads, status updates, reasoning inbox, audits and canonical writeback retain that scope. Sessions with identical names in different identity partitions are separate jobs. Legacy owner jobs cannot be claimed by a broader-mode worker. Approval requires both review and canonical write authority; reason-task leases do not bypass task scope.

Runtime quotas are reserved atomically before foreground dispatch or background work. Over-budget background jobs are deferred without consuming retry attempts or touching evidence. MCP session/body ceilings use the supported SDK transport controls. Scoped metrics expose numeric data for the authorized tenant/user partition only. Operational details and upgrade/backup boundaries are in `../docs/TENANCY_OPERATIONS.md`.

## Typed relation tools

The strict public schemas derive from RelationRecallRequest, RelationProposalRequest and
RelationReviewRequest. Recall is explicit from known seeds, not an automatic search side
effect; it returns bounded paths and complete authorized proof context. Recall quota charges
the requested node budget. Proposal and review charge a canonical write. Read/write/admin
checks occur before the corresponding storage visibility or mutation. Review uses an
optimistic active source UUID checked under native Evolution locks. Unknown fields fail
validation. Compact ordinary recall omits server indexes/full relation bundles and includes
a small relation summary; exact/full reads preserve canonical assertions.

See `RELATION_TRAVERSAL.md`, `../TOOL_GUIDE.md` and
`../docs/RELATION_ROLLOUT.md` for temporal, context-budget and activation boundaries.
