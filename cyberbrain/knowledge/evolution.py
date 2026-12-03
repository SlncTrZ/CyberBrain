# SPDX-License-Identifier: MPL-2.0

from __future__ import annotations

import os
import tempfile
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from threading import Lock
from typing import Any
from uuid import UUID

from cyberbrain.core.content import content_hash, normalize_content
from cyberbrain.core.errors import ConfigurationError, ConflictError
from cyberbrain.core.secrets import SecretScanner
from cyberbrain.embedding.base import EmbeddingProvider
from cyberbrain.relations.admission import admit_relations, require_review_authority
from cyberbrain.relations.index import INDEX_KEY, project_relations
from cyberbrain.relations.models import (
    RELATIONS_KEY,
    EntityRef,
    RelationStatus,
    bundle_from_extensions,
)
from cyberbrain.schemas.models import (
    IdentityTrust,
    KnowledgeRecord,
    KnowledgeRecordClass,
    KnowledgeStatus,
    Origin,
    RetentionDirective,
    Verification,
    utc_now,
)
from cyberbrain.storage.base import PointRepository
from cyberbrain.tenancy import current_authority
from cyberbrain.tenancy.enforcement import TenancyOperation
from cyberbrain.tenancy.runtime import IDENTITY_FIELDS, scoped_values

_EVOLUTION_STATE_KEY = "_evolution_state"
_EVOLUTION_PREVIOUS_ID_KEY = "_evolution_previous_id"
_DEFAULT_LOCK_FILENAME = "knowledge_evolution.lock"
_MAX_IDENTITY_LOCKS = 1024
_PENDING = "pending_activation"
_COMMITTED = "committed"
_ABORTED = "aborted"
# Similarity window used to locate the active version for one identity and
# context scope. A window that comes back full proves nothing about rows
# outside it: ``context_split`` legitimately keeps more active versions than
# the window holds. Such a saturated window is therefore resolved with a
# bounded scroll over the identity partition, and the store fails closed when
# even that partition cannot be enumerated.
_ACTIVE_VERSION_WINDOW = 10
_UNIQUENESS_SCAN_LIMIT = 256


class EvolutionOutcome(StrEnum):
    """Outcomes of a knowledge store request (see specs/EVOLUTION_SPEC.md).

    ``CONTEXT_SPLIT`` labels the insert path taken when the same canonical
    entity already exists under a *different* context scope: both versions
    stay valid, each under its own context. ``REJECT`` labels a store that
    performs no write because the input failed validation, evidence,
    security, or consistency requirements; it is surfaced as a raised error
    carrying the reason (never a silent no-op).
    """

    INSERT_NEW = "insert_new"
    NO_CHANGE = "no_change"
    EVOLVE = "evolve"
    CONTEXT_SPLIT = "context_split"
    REJECT = "reject"


@dataclass(frozen=True)
class EvolutionResult:
    outcome: EvolutionOutcome
    record: KnowledgeRecord
    previous_id: UUID | None = None


class KnowledgeEvolutionService:
    def __init__(
        self,
        *,
        repository: PointRepository,
        embedding: EmbeddingProvider,
        collection: str,
        secret_scanner: SecretScanner | None = None,
        process_lock_file: str | None = None,
        episodic_collection: str | None = None,
    ) -> None:
        self._repository = repository
        self._embedding = embedding
        self._collection = collection
        self._episodic_collection = episodic_collection
        self._secret_scanner = secret_scanner or SecretScanner()
        # A missing lock file used to mean "no cross-process lock at all",
        # which silently disabled multi-process safety for every deployment
        # that did not set CYBERBRAIN_KNOWLEDGE_EVOLUTION_LOCK_FILE.
        # Default to a lock under the deployment data dir instead; an
        # explicitly configured path still wins.
        self._process_lock_file = (
            process_lock_file
            if process_lock_file is not None
            else self._default_process_lock_file()
        )
        self._locks: OrderedDict[str, Lock] = OrderedDict()
        self._locks_guard = Lock()

    def _identity_key(
        self,
        *,
        domain: str,
        topic: str,
        entity_type: str,
        entity_name: str,
        context: dict[str, Any] | None,
        identity_values: dict[str, Any] | None = None,
    ) -> str:
        context_items = sorted((context or {}).items())
        return "|".join(
            [
                domain.strip().lower(),
                topic.strip().lower(),
                entity_type.strip().lower(),
                entity_name.strip().lower(),
                repr(context_items),
                repr(sorted((identity_values or {}).items())),
            ]
        )

    @staticmethod
    def _default_process_lock_file() -> str | None:
        """Default cross-process lock location for deployments without one.

        Derived from the deployment data dir (the directory holding the
        SQLite state, via ``CYBERBRAIN_QUOTA_DB``), falling back to the OS
        temp dir when the data dir cannot be created (e.g. read-only test
        hosts). Returns ``None`` only when neither location is usable.
        """
        quota_db = os.environ.get("CYBERBRAIN_QUOTA_DB") or "/data/quotas.sqlite"
        candidates = [
            Path(quota_db).expanduser().parent / _DEFAULT_LOCK_FILENAME,
            Path(tempfile.gettempdir()) / f"cyberbrain_{_DEFAULT_LOCK_FILENAME}",
        ]
        for candidate in candidates:
            try:
                candidate.parent.mkdir(parents=True, exist_ok=True)
                return str(candidate)
            except OSError:
                continue
        return None

    def _lock_for(self, identity: str) -> Lock:
        with self._locks_guard:
            existing = self._locks.get(identity)
            if existing is not None:
                self._locks.move_to_end(identity)
                return existing
            if len(self._locks) >= _MAX_IDENTITY_LOCKS:
                # Evict the oldest lock no other thread currently holds.
                # A held lock is never evicted: dropping it would let a
                # later caller mint a second lock for the same identity
                # and defeat the per-identity exclusion.
                for old_identity, old_lock in self._locks.items():
                    if not old_lock.locked():
                        del self._locks[old_identity]
                        break
            lock = Lock()
            self._locks[identity] = lock
            return lock

    @contextmanager
    def _process_guard(self):
        if self._process_lock_file is None:
            yield
            return
        try:
            import fcntl
        except ImportError as exc:
            raise RuntimeError("knowledge evolution process lock requires fcntl support") from exc
        path = Path(self._process_lock_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a+b") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def _active_filter(
        self,
        *,
        domain: str,
        topic: str,
        entity_type: str,
        entity_name: str,
        identity_values: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        result = {
            "must": [
                {"key": "domain", "match": {"value": domain}},
                {"key": "topic", "match": {"value": topic}},
                {"key": "entity_type", "match": {"value": entity_type}},
                {"key": "entity_name", "match": {"value": entity_name}},
                {"key": "status", "match": {"value": KnowledgeStatus.ACTIVE.value}},
            ]
        }

        if identity_values is not None:
            result["must"].extend(self._partition_conditions(identity_values))
        return result

    def _pending_filter(
        self,
        *,
        domain: str,
        topic: str,
        entity_type: str,
        entity_name: str,
        identity_values: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        result = {
            "must": [
                {"key": "domain", "match": {"value": domain}},
                {"key": "topic", "match": {"value": topic}},
                {"key": "entity_type", "match": {"value": entity_type}},
                {"key": "entity_name", "match": {"value": entity_name}},
                {"key": "status", "match": {"value": KnowledgeStatus.DEPRECATED.value}},
                {
                    "key": f"extensions.{_EVOLUTION_STATE_KEY}",
                    "match": {"value": _PENDING},
                },
            ]
        }

        if identity_values is not None:
            result["must"].extend(self._partition_conditions(identity_values))
        return result

    def reconcile_pending(self, *, max_pending: int = 1000) -> int:
        authority = current_authority()
        if authority is not None and authority.grant.scope.as_dict():
            raise ConfigurationError("global reconciliation is unavailable to scoped callers")
        if max_pending < 1:
            raise ValueError("max_pending must be >= 1")
        with self._process_guard():
            points = self._repository.scroll(
                self._collection,
                qdrant_filter={
                    "must": [
                        {"key": "status", "match": {"value": KnowledgeStatus.DEPRECATED.value}},
                        {
                            "key": f"extensions.{_EVOLUTION_STATE_KEY}",
                            "match": {"value": _PENDING},
                        },
                    ]
                },
                limit=max_pending + 1,
            )
            pending = [
                point
                for point in points
                if (point.get("payload") or {}).get("status") == KnowledgeStatus.DEPRECATED.value
                and self._pending_state(point) == _PENDING
            ]
            if len(pending) > max_pending:
                raise ConflictError("pending evolution reconciliation limit exceeded")

            identities: dict[str, tuple] = {}
            for point in pending:
                payload = point.get("payload") or {}
                required = {
                    key: str(payload.get(key) or "").strip()
                    for key in ("domain", "topic", "entity_type", "entity_name")
                }
                if not all(required.values()):
                    raise ConflictError("pending evolution is missing canonical identity fields")
                context = dict(payload.get("context") or {})
                partition = {key: payload.get(key) for key in IDENTITY_FIELDS}
                partition["record_class"] = payload.get("record_class", "knowledge")
                identity = self._identity_key(
                    domain=required["domain"],
                    topic=required["topic"],
                    entity_type=required["entity_type"],
                    entity_name=required["entity_name"],
                    context=context,
                    identity_values=partition,
                )
                if identity in identities:
                    raise ConflictError(
                        "multiple pending evolutions exist for canonical entity identity"
                    )
                identities[identity] = (
                    required["domain"],
                    required["topic"],
                    required["entity_type"],
                    required["entity_name"],
                    context,
                    partition,
                )

            for identity, values in identities.items():
                domain, topic, entity_type, entity_name, context, partition = values
                with self._lock_for(identity):
                    self._recover_pending(
                        domain=domain,
                        topic=topic,
                        entity_type=entity_type,
                        entity_name=entity_name,
                        context=context,
                        identity_values=partition,
                    )
            return len(identities)

    def store(
        self,
        *,
        content: str,
        domain: str,
        topic: str,
        entity_type: str,
        entity_name: str,
        summary: str | None = None,
        record_class: KnowledgeRecordClass = KnowledgeRecordClass.KNOWLEDGE,
        tenant: str | None = None,
        user: str | None = None,
        agent: str | None = None,
        project: str | None = None,
        session_id: str | None = None,
        identity_trust: IdentityTrust = IdentityTrust.UNSPECIFIED,
        ordinary_recall: bool = True,
        retention_directive: RetentionDirective = RetentionDirective.DEFAULT,
        change_reason: str | None = None,
        importance: str | None = None,
        verification: Verification = Verification.UNVERIFIED,
        confidence: float | None = None,
        provenance_type: str | None = None,
        source: str | None = None,
        evidence_ids: list[UUID] | None = None,
        origin: Origin = Origin.INGESTION,
        dream_run_id: str | None = None,
        negative_knowledge: bool = False,
        context: dict[str, Any] | None = None,
        extensions: dict[str, Any] | None = None,
        force_evolution: bool = False,
        expected_previous_id: UUID | None = None,
    ) -> EvolutionResult:
        identity_values = scoped_values(
            dict(tenant=tenant, user=user, agent=agent, project=project, session_id=session_id),
            operation=TenancyOperation.KNOWLEDGE_WRITE,
        )
        tenant, user, agent, project, session_id = (
            identity_values[field] for field in IDENTITY_FIELDS
        )
        identity_values["record_class"] = KnowledgeRecordClass(record_class).value
        normalized = normalize_content(content)
        self._secret_scanner.assert_safe(
            normalized,
            summary,
            project,
            change_reason,
            source,
            repr(context or {}),
            repr(extensions or {}),
        )
        # Identity fields are scanned as their own values: a secret
        # smuggled into topic/entity_name/domain would otherwise slip past
        # the gate (context/extensions reprs do not contain them).
        self._secret_scanner.assert_safe_dict(
            {
                "domain": domain,
                "topic": topic,
                "entity_type": entity_type,
                "entity_name": entity_name,
            },
            ("domain", "topic", "entity_type", "entity_name"),
        )
        extensions_value = dict(extensions or {})
        # The embedding backend only vectors a prefix of long content; say
        # so on the record instead of silently storing a mismatched vector.
        max_text_chars = getattr(self._embedding, "max_text_chars", None)
        if max_text_chars is not None and len(normalized) > max_text_chars:
            extensions_value["embedding_truncated"] = True
        if INDEX_KEY in extensions_value:
            raise ConfigurationError("relation index is server-owned")
        relation_bundle = None
        if RELATIONS_KEY in extensions_value:
            if KnowledgeRecordClass(record_class) != KnowledgeRecordClass.KNOWLEDGE:
                raise ConfigurationError("relations require canonical Knowledge")
            try:
                source_ref = EntityRef.from_payload({
                    "domain": domain, "topic": topic, "entity_type": entity_type,
                    "entity_name": entity_name, "context": context or {},
                    **{key: identity_values[key] for key in IDENTITY_FIELDS},
                })
            except (TypeError, ValueError) as exc:
                raise ConfigurationError("invalid relation source identity") from exc
            relation_bundle = admit_relations(
                raw=extensions_value[RELATIONS_KEY], source=source_ref,
                repository=self._repository, knowledge_collection=self._collection,
                episodic_collection=self._episodic_collection,
            )
            extensions_value[RELATIONS_KEY] = relation_bundle.model_dump(mode="json")
        digest = content_hash(normalized)
        context_value = context or {}
        identity = self._identity_key(
            domain=domain,
            topic=topic,
            entity_type=entity_type,
            entity_name=entity_name,
            context=context_value,
            identity_values=identity_values,
        )

        with self._process_guard():
            with self._lock_for(identity):
                self._recover_pending(
                    domain=domain,
                    topic=topic,
                    entity_type=entity_type,
                    entity_name=entity_name,
                    context=context_value,
                    identity_values=identity_values,
                )

                # The lookup vector must be comparable with the stored vector,
                # which embeds the full content. Include a content excerpt so
                # the lookup is not just an identity label.
                lookup_text = f"{topic} {entity_name} {normalized[:1000]}".strip()
                lookup_vector = self._embedding.embed(lookup_text)
                active = self._repository.search(
                    self._collection,
                    vector=lookup_vector,
                    limit=_ACTIVE_VERSION_WINDOW,
                    qdrant_filter=self._active_filter(
                        domain=domain,
                        topic=topic,
                        entity_type=entity_type,
                        entity_name=entity_name,
                        identity_values=identity_values,
                    ),
                )

                exact_context = self._exact_context_points(
                    active, context_value, identity_values
                )
                if len(active) >= _ACTIVE_VERSION_WINDOW:
                    # The similarity window is saturated, so the same-context
                    # active version may simply be outside it. Deciding "no
                    # previous version" from that window would insert a
                    # second active record beside the existing one; resolve
                    # the predecessor from the identity partition instead.
                    partition = self._repository.scroll(
                        self._collection,
                        qdrant_filter=self._active_partition_filter(
                            domain=domain,
                            topic=topic,
                            entity_type=entity_type,
                            entity_name=entity_name,
                            context=context_value,
                            identity_values=identity_values,
                        ),
                        limit=_UNIQUENESS_SCAN_LIMIT + 1,
                    )
                    if len(partition) > _UNIQUENESS_SCAN_LIMIT:
                        raise ConflictError(
                            "active version uniqueness is not provable for "
                            "canonical entity identity"
                        )
                    exact_context = self._exact_context_points(
                        partition, context_value, identity_values
                    )
                if len(exact_context) > 1:
                    raise ConflictError(
                        "multiple active versions exist for canonical entity identity"
                    )

                previous = exact_context[0] if exact_context else None
                previous_payload = (previous or {}).get("payload") or {}
                previous_id = UUID(str(previous["id"])) if previous else None

                if expected_previous_id is not None and previous_id != expected_previous_id:
                    raise ConflictError("Knowledge source version changed; reload before review")

                same_content = previous_payload.get("content_hash") == digest
                previous_relations = bundle_from_extensions(
                    previous_payload.get("extensions") or {}
                )
                if previous_relations.edges and relation_bundle is not None and (
                    EntityRef.from_payload(previous_payload).key != source_ref.key
                ):
                    raise ConflictError(
                        "relation entity context changed; explicit migration required"
                    )
                # Omitted relation metadata preserves an exact retry. A content change
                # without explicit relations drops old assertions instead of inheriting them.
                relations_changed = (
                    relation_bundle is not None
                    and relation_bundle.digest != previous_relations.digest
                ) or (
                    relation_bundle is None and (not same_content or force_evolution)
                    and bool(previous_relations.edges)
                )
                if relations_changed and any(
                    edge.status != RelationStatus.PROPOSED for edge in previous_relations.edges
                ):
                    require_review_authority()

                if (
                    previous
                    and same_content
                    and not relations_changed
                    and not force_evolution
                ):
                    return EvolutionResult(
                        outcome=EvolutionOutcome.NO_CHANGE,
                        record=KnowledgeRecord.model_validate(previous_payload),
                        previous_id=previous_id,
                    )

                version = int(previous_payload.get("version", 0)) + 1 if previous else 1
                now = utc_now()
                base_extensions = dict(extensions_value)
                if KnowledgeRecordClass(record_class) == KnowledgeRecordClass.KNOWLEDGE:
                    base_extensions[INDEX_KEY] = project_relations(
                        {
                            "domain": domain,
                            "topic": topic,
                            "entity_type": entity_type,
                            "entity_name": entity_name,
                            "context": context_value,
                            **{key: identity_values[key] for key in IDENTITY_FIELDS},
                            "extensions": base_extensions,
                        }
                    )
                record = KnowledgeRecord(
                    content=normalized,
                    summary=summary,
                    record_class=record_class,
                    domain=domain,
                    topic=topic,
                    entity_type=entity_type,
                    entity_name=entity_name,
                    tenant=tenant,
                    user=user,
                    agent=agent,
                    project=project,
                    session_id=session_id,
                    identity_trust=identity_trust,
                    version=version,
                    status=(
                        KnowledgeStatus.DEPRECATED
                        if previous_id is not None
                        else KnowledgeStatus.ACTIVE
                    ),
                    supersedes_id=previous_id,
                    change_reason=change_reason,
                    importance=importance,
                    verification=verification,
                    confidence=confidence,
                    provenance_type=provenance_type,
                    source=source,
                    evidence_ids=evidence_ids or [],
                    origin=origin,
                    dream_run_id=dream_run_id,
                    negative_knowledge=negative_knowledge,
                    content_hash=digest,
                    embedding_version=self._embedding.version,
                    ordinary_recall=ordinary_recall,
                    retention_directive=retention_directive,
                    context=context_value,
                    extensions=self._staging_extensions(base_extensions, previous_id),
                    created_at=now,
                    updated_at=now,
                )
                vector = self._embedding.embed(record.content)
                self._repository.upsert(
                    self._collection,
                    point_id=record.id,
                    vector=vector,
                    payload=record.model_dump(mode="json"),
                )

                if previous_id is None:
                    # Same canonical entity exists under a different context
                    # scope: both versions stay valid (context_split), it is
                    # not a plain first insert.
                    outcome = (
                        EvolutionOutcome.CONTEXT_SPLIT
                        if active
                        else EvolutionOutcome.INSERT_NEW
                    )
                    return EvolutionResult(outcome=outcome, record=record)

                self._commit_staged_evolution(
                    staged=record,
                    previous_id=previous_id,
                    previous_payload=previous_payload,
                )
                committed = record.model_copy(
                    update={
                        "status": KnowledgeStatus.ACTIVE,
                        "extensions": self._committed_extensions(base_extensions),
                        "updated_at": now,
                    }
                )
                return EvolutionResult(
                    outcome=EvolutionOutcome.EVOLVE,
                    record=committed,
                    previous_id=previous_id,
                )

    def _recover_pending(
        self,
        *,
        domain: str,
        topic: str,
        entity_type: str,
        entity_name: str,
        context: dict[str, Any],
        identity_values: dict[str, Any] | None = None,
    ) -> None:
        pending = self._repository.scroll(
            self._collection,
            qdrant_filter=self._pending_filter(
                domain=domain,
                topic=topic,
                entity_type=entity_type,
                entity_name=entity_name,
                identity_values=identity_values,
            ),
            limit=20,
        )
        exact = [
            point
            for point in pending
            if (point.get("payload") or {}).get("context", {}) == context
            and self._pending_state(point) == _PENDING
            and self._same_partition(point.get("payload") or {}, identity_values or {})
        ]
        if not exact:
            return
        if len(exact) > 1:
            raise ConflictError("multiple pending evolutions exist for canonical entity identity")

        point = exact[0]
        payload = point.get("payload") or {}
        staged_id = UUID(str(point["id"]))
        previous_raw = (payload.get("extensions") or {}).get(_EVOLUTION_PREVIOUS_ID_KEY)
        if not previous_raw:
            raise ConflictError("pending evolution is missing previous knowledge id")
        previous_id = UUID(str(previous_raw))

        previous = self._repository.retrieve(self._collection, previous_id)
        if previous is None:
            raise ConflictError("pending evolution previous knowledge record is missing")
        previous_payload = previous.get("payload") or {}
        if not self._same_partition(previous_payload, identity_values or {}):
            raise ConflictError("pending evolution predecessor scope differs")
        previous_status = previous_payload.get("status")
        previous_next = previous_payload.get("superseded_by_id")

        if previous_status == KnowledgeStatus.ACTIVE.value:
            if previous_next not in (None, "", str(staged_id)):
                raise ConflictError("active previous record points to a different successor")
            self._repository.set_payload(
                self._collection,
                point_id=previous_id,
                payload={
                    "status": KnowledgeStatus.SUPERSEDED.value,
                    "superseded_by_id": str(staged_id),
                    "updated_at": utc_now().isoformat(),
                },
            )
        elif not (
            previous_status == KnowledgeStatus.SUPERSEDED.value
            and str(previous_next) == str(staged_id)
        ):
            raise ConflictError("pending evolution previous record is in an inconsistent state")

        self._activate_staged(staged_id, payload)

    def _commit_staged_evolution(
        self,
        *,
        staged: KnowledgeRecord,
        previous_id: UUID,
        previous_payload: dict[str, Any],
    ) -> None:
        current_next = previous_payload.get("superseded_by_id")
        if current_next not in (None, "", str(staged.id)):
            raise ConflictError("previous knowledge already points to a different successor")

        now = utc_now()
        self._repository.set_payload(
            self._collection,
            point_id=previous_id,
            payload={
                "status": KnowledgeStatus.SUPERSEDED.value,
                "superseded_by_id": str(staged.id),
                "updated_at": now.isoformat(),
            },
        )
        try:
            self._activate_staged(staged.id, staged.model_dump(mode="json"))
        except Exception:
            # The pending staged record remains recoverable. A later store call
            # completes activation after verifying the predecessor linkage.
            raise

    def _activate_staged(self, staged_id: UUID, payload: dict[str, Any]) -> None:
        extensions = dict(payload.get("extensions") or {})
        extensions[_EVOLUTION_STATE_KEY] = _COMMITTED
        extensions.pop(_EVOLUTION_PREVIOUS_ID_KEY, None)
        self._repository.set_payload(
            self._collection,
            point_id=staged_id,
            payload={
                "status": KnowledgeStatus.ACTIVE.value,
                "extensions": extensions,
                "updated_at": utc_now().isoformat(),
            },
        )

    @staticmethod
    def _staging_extensions(
        extensions: dict[str, Any],
        previous_id: UUID | None,
    ) -> dict[str, Any]:
        result = dict(extensions)
        if previous_id is None:
            return result
        result[_EVOLUTION_STATE_KEY] = _PENDING
        result[_EVOLUTION_PREVIOUS_ID_KEY] = str(previous_id)
        return result

    @staticmethod
    def _committed_extensions(extensions: dict[str, Any]) -> dict[str, Any]:
        result = dict(extensions)
        result[_EVOLUTION_STATE_KEY] = _COMMITTED
        result.pop(_EVOLUTION_PREVIOUS_ID_KEY, None)
        return result

    @staticmethod
    def _pending_state(point: dict[str, Any]) -> str | None:
        payload = point.get("payload") or {}
        extensions = payload.get("extensions") or {}
        return extensions.get(_EVOLUTION_STATE_KEY)

    def _exact_context_points(
        self,
        points: list[dict[str, Any]],
        context: dict[str, Any],
        identity_values: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """Filter candidate points down to the exact context-scoped version.

        Context equality is always verified here: any narrowed repository
        filter used before this step is only a superset (structured context
        values cannot narrow a Qdrant filter safely).
        """
        return [
            point
            for point in points
            if (point.get("payload") or {}).get("context", {}) == context
            and self._same_partition(point.get("payload") or {}, identity_values)
        ]

    def _active_partition_filter(
        self,
        *,
        domain: str,
        topic: str,
        entity_type: str,
        entity_name: str,
        context: dict[str, Any],
        identity_values: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Active-version filter narrowed by scalar context values.

        Only scalar context values narrow the filter. A value Qdrant cannot
        match exactly (object/array) is skipped so the partition scan stays a
        strict superset of the exact context scope; callers must still verify
        exact context equality.
        """
        qdrant_filter = self._active_filter(
            domain=domain,
            topic=topic,
            entity_type=entity_type,
            entity_name=entity_name,
            identity_values=identity_values,
        )
        for key, value in sorted((context or {}).items()):
            if isinstance(value, (bool, int, str)):
                qdrant_filter["must"].append(
                    {"key": f"context.{key}", "match": {"value": value}}
                )
        return qdrant_filter

    @staticmethod
    def _same_partition(payload: dict[str, Any], identity_values: dict[str, Any]) -> bool:
        return all(
            payload.get(key) == identity_values.get(key) for key in IDENTITY_FIELDS
        ) and payload.get("record_class", "knowledge") == identity_values.get(
            "record_class", "knowledge"
        )

    @staticmethod
    def _partition_conditions(identity_values: dict[str, Any]) -> list[dict]:
        conditions = [
            {"key": key, "match": {"value": identity_values[key]}}
            if identity_values.get(key) is not None else {"is_empty": {"key": key}}
            for key in IDENTITY_FIELDS
        ]
        record_class = identity_values.get("record_class", "knowledge")
        if record_class == "knowledge":
            conditions.append({"should": [
                {"key": "record_class", "match": {"value": record_class}},
                {"is_empty": {"key": "record_class"}},
            ]})
        else:
            conditions.append({"key": "record_class", "match": {"value": record_class}})
        return conditions
