# Prediction / Outcome / Prediction Error Specification v1

> Status: Initial cognitive learning mechanism.
> Scope: Episodic learning evidence only.

## Purpose

This mechanism captures what was expected before an action or decision, then later records what actually happened. The caller may be an explicit causal-learning integration rather than the acting agent itself.

CyberBrain stores both records as canonical Episodic Memory and derives a bounded prediction-error
signal without treating either the prediction or the caller's assessment as canonical truth.

This mechanism does not implement metacognition, salience, self-modeling, or automatic strategy
changes. Those are separate roadmap stages.

## Invariants

- Prediction and Outcome are canonical Episode records in cyberbrain_episodic.
- No third cognitive or learning collection is introduced.
- A Prediction has one immutable Episode ID that is also its prediction_id.
- An Outcome references the Prediction by prediction_id.
- Outcome session/agent/project/topic identity is inherited from the Prediction rather than supplied
  again by the caller.
- Prediction confidence is bounded to 0..1.
- Assessment is explicit and finite; CyberBrain does not ask an LLM to infer it inside the storage
  layer.
- Prediction error is a learning signal, not truth confidence.
- Prediction/Outcome records have no direct Knowledge write authority.
- Dreaming may use these Episodes as evidence through the existing provenance and promotion gates.
- Prediction evidence must exist before the outcome is known. CyberBrain must never fabricate a prior Prediction retrospectively from a post-outcome summary.
- Prediction operations are an explicit causal-learning surface, not a required ordinary-agent memory read/write loop.
- When the authenticated runtime binds one trusted agent identity, Prediction record/read/calibration operations are forcibly scoped to that agent and a conflicting caller-supplied `agent` value fails closed.
- Under trusted agent binding, `prediction_resolve` must verify that the referenced Prediction belongs to the trusted agent before persisting the Outcome.

## Prediction record

Canonical MCP operation:

    prediction_record

Required input:

    expected_outcome
    confidence
    session_id
    event_time

Optional input:

    action
    rationale
    channel
    agent
    project
    topic
    strategy_tags
    keywords
    importance
    correlation_id

Recording is near real-time: `event_time` may be at most 5 minutes in the future (clock-skew allowance) and at most 1 hour in the past. A genuinely new Prediction outside that window is rejected as a retrospective reconstruction and writes nothing. A correlation-id retry of an already stored Prediction is exempt from the age bound, because it returns the original record rather than writing.

The stored Episode uses:

    source = cognitive_prediction

and contains:

    context.cognition.kind = prediction
    context.cognition.prediction_id = <Episode id>
    context.cognition.expected_outcome = <expected outcome>
    context.cognition.confidence = <0..1>

Optional action/rationale values remain inside the same cognition context. Optional `strategy_tags[]` are stored prospectively inside `context.cognition`; they are explicit workflow/strategy labels available to later M6 correlational analysis and must not be reconstructed after the outcome. When one trusted agent identity is bound by the authenticated runtime, stored `agent` attribution is taken from that trusted boundary, the Episode is marked `identity_trust=authenticated`, and a conflicting payload value is rejected rather than used.

### Correlation retry contract

With `correlation_id`, authorize and resolve concrete write attribution before deriving the ID.
The fingerprint uses an unambiguous JSON encoding of tenant, user, agent, project, session and
correlation. A retry returns the first valid scoped Prediction, including its original expectation,
confidence and event time; changed retry inputs cannot overwrite prospective evidence. Invalid
stored identity or cognition provenance fails closed. Write-only grants can create and retry their
own Prediction; this exact retry lookup is part of the authorized write operation.

Runtime instances serialize correlated read/create pairs with 64 bounded lock stripes. Linux
process locks derive from the shared `dream_queue_db` path; all workers targeting the same canonical
store must share that state volume and path. Lock acquisition is bounded to 30 seconds and failure
has no storage side effect. This is single-host coordination, not distributed consensus. Direct
internal service construction without a process-lock path coordinates threads/service instances
only. Qdrant remains the canonical record; no extra canonical collection or Prediction ledger is
introduced. A retry after an ambiguous successful write reads the original stored record.

Existing Prediction IDs remain valid for resolve. The scoped fingerprint supersedes the earlier
release-candidate fingerprint; integrations must retain returned IDs rather than derive them.

## Outcome record

Canonical MCP operation:

    prediction_resolve

Required input:

    prediction_id
    observed_outcome
    assessment
    event_time

Allowed assessment values:

    confirmed
    partially_confirmed
    contradicted
    indeterminate

The referenced Episode must be a valid canonical Prediction. Resolving an arbitrary Episode as a
Prediction fails explicitly. When trusted agent identity is bound, the Prediction's persisted `agent`
must match that trusted agent before Outcome persistence; the resolve payload does not get to provide
or override agent identity.

The stored Outcome Episode uses:

    source = cognitive_outcome

and inherits the Prediction's:

    session_id
    channel
    agent
    project
    topic
    keywords
    importance
    identity_trust

Its cognition context contains at least:

    kind
    prediction_id
    expected_outcome
    prediction_confidence
    observed_outcome
    assessment
    prediction_error_class
    confidence_weighted_error

## Deterministic prediction-error signal

CyberBrain derives the first version of prediction error as:

    confirmed:
      prediction_error_class = none
      confidence_weighted_error = 0

    partially_confirmed:
      prediction_error_class = partial
      confidence_weighted_error = prediction_confidence * 0.5

    contradicted:
      prediction_error_class = full
      confidence_weighted_error = prediction_confidence

    indeterminate:
      prediction_error_class = indeterminate
      confidence_weighted_error = null

This value is deliberately simple and transparent. It does not measure semantic distance between
the expected and observed outcomes.

A high-confidence contradicted prediction therefore produces a larger calibration signal than a
low-confidence contradicted prediction, but it still does not prove why the prediction failed.

## Observation interface

Canonical read-only MCP operation:

    prediction_observe

Optional filters:

    session_id
    agent
    project
    topic
    limit

The observation summary reports:

    predictions_total
    outcomes_total
    resolved_predictions
    unresolved_predictions
    duplicate_outcomes
    mean_prediction_confidence
    mean_confidence_weighted_error
    assessment_counts
    error_class_counts
    may_be_truncated
    sample_limit
    filters

When more than one Outcome references the same Prediction, observation metrics use the latest Outcome for assessment/error distributions so calibration-like signals are not double-counted. Extra Outcomes are reported separately through duplicate_outcomes.

The summary is descriptive only. It does not classify an agent as overconfident/underconfident and does not write Knowledge. Under trusted agent binding, the `agent` filter is forced to the trusted agent and cross-agent substitution fails closed.

## Pending prediction interface

Canonical read-only MCP operation:

    prediction_pending

Optional filters:

    session_id
    agent
    project
    topic
    limit
    scan_limit

The result contains unresolved Predictions in deterministic event-time order and includes the prediction ID, expected outcome, prior confidence, action, and inherited identity context needed to resolve the event later.

The implementation scans bounded Prediction and Outcome samples. If either scan reaches scan_limit,
or the pending population exceeds the returned limit, it returns:

    may_be_incomplete = true

Callers must then treat the list as a partial view rather than the complete unresolved population.
Correlation matching requires an explicitly complete envelope; a legacy list, missing flag or
non-boolean flag cannot establish uniqueness. A direct Prediction ID remains the explicit resolve path.

This tool does not create reminders, change prediction state, or infer an Outcome. Under trusted agent binding, the unresolved worklist is forcibly narrowed to the trusted agent.

Explicit causal-integration loop:

    pre-action event
        ↓
    prediction_record
        ↓
    observed action result
        ↓
    prediction_resolve
        ↓
    automatic Dreaming evidence lifecycle

`prediction_pending` and `prediction_observe` remain bounded inspection/control surfaces. A normal memory consumer/producer does not need to call them merely to store or recall CyberBrain data.

## Dreaming integration

Prediction and Outcome Episodes already flow through canonical episodic retrieval.

Dreaming evidence preserves context.cognition metadata, allowing later reasoning to distinguish:

- what was expected;
- prior confidence;
- what was observed;
- how the caller assessed the relation;
- the deterministic prediction-error signal.

Dreaming may derive evidence-backed lessons from repeated Prediction/Outcome pairs, but those
lessons still pass the standard evidence, review, provenance, and Knowledge Evolution gates.

## Non-goals

This mechanism does not:

- infer assessment automatically;
- decide whether an agent is generally overconfident;
- assign salience;
- mutate an agent self-model;
- automatically change prompts or strategy;
- delete or rewrite the original Prediction;
- claim that confidence_weighted_error is a neurological prediction-error model.

Those behaviors require separate specifications and evidence before implementation.

## Observation requirement

During ongoing Prediction Learning and Calibration observation, real usage should establish:

- whether causal integrations reliably capture predictions before consequential actions;
- whether assessment categories are expressive enough;
- whether callers overuse indeterminate or partially_confirmed;
- whether the error signal helps Dreaming discover reusable lessons;
- whether duplicate or long-horizon outcomes need stronger lifecycle rules.

Any schema expansion should be driven by those observations rather than added speculatively.

For M6 Agent Self-Model, only prospectively valid Prediction/Outcome evidence with preserved identity and causal order may contribute to recurring capability/limitation/workflow hypotheses. Historical prose must not be converted into synthetic prior confidence or strategy labels. Current source M6 extraction requires trusted `identity_trust=authenticated` pairs for readiness/generation; historical/pre-P3 agent strings remain `legacy_untrusted`. See `AGENT_SELF_MODEL.md`.
