# SPDX-License-Identifier: MPL-2.0
"""Stage a new embedding space for one or both canonical collections.

Reads the configured embedding runtime, re-embeds stored ``content`` into
``<collection>__reembed_<fingerprint>``, and never touches the live collection.
Staging is resumable: pass a checkpoint path and re-run the same command.

Updated: 2026-12-09 12:40
"""

from __future__ import annotations

import argparse
import json
import sys

from cyberbrain.core.settings import Settings
from cyberbrain.embedding.ollama import OllamaEmbeddingProvider
from cyberbrain.migrations.reembed import (
    DEFAULT_PAGE_SIZE,
    ReembedCheckpoint,
    ReembedStager,
    staging_collection_name,
)
from cyberbrain.storage.qdrant import QdrantRepository


def main() -> None:
    # Migration tooling reads Qdrant/embedding settings only; the MCP runtime
    # contract (auth token, quotas) is deliberately not required here.
    settings = Settings()

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--source",
        action="append",
        default=None,
        help="Collection to stage (repeatable). Default: both canonical collections.",
    )
    parser.add_argument("--checkpoint", default=None, help="Resume file path (per source).")
    parser.add_argument("--page-size", type=int, default=DEFAULT_PAGE_SIZE)
    parser.add_argument("--dry-run", action="store_true", help="Count work without writing.")
    args = parser.parse_args()

    sources = args.source or [
        settings.knowledge_collection,
        settings.episodic_collection,
    ]
    if settings.embedding_dimension <= 0 or not settings.embedding_version.strip():
        print(
            json.dumps({
                "status": "error",
                "error": (
                    "CYBERBRAIN_EMBEDDING_DIMENSION must be > 0 and "
                    "CYBERBRAIN_EMBEDDING_VERSION must not be empty"
                ),
            }),
            file=sys.stderr,
        )
        raise SystemExit(2)
    embedding = OllamaEmbeddingProvider(
        base_url=settings.embedding_url,
        model=settings.embedding_model,
        dimension=settings.embedding_dimension,
        version=settings.embedding_version,
    )
    probe = embedding.embed("cyberbrain reembed probe")
    if len(probe) != settings.embedding_dimension:
        print(
            json.dumps({
                "status": "error",
                "error": (
                    "embedding dimension mismatch: "
                    f"configured {settings.embedding_dimension}, runtime {len(probe)}"
                ),
            }),
            file=sys.stderr,
        )
        raise SystemExit(2)

    repository = QdrantRepository(
        base_url=settings.qdrant_url,
        api_key=settings.qdrant_api_key,
    )
    try:
        reports = []
        for source in sources:
            checkpoint_path = (
                f"{args.checkpoint}.{staging_collection_name(source, embedding.version)}"
                if args.checkpoint
                else None
            )
            stager = ReembedStager(
                repository=repository,
                embedding=embedding,
                checkpoint=ReembedCheckpoint(checkpoint_path),
                page_size=args.page_size,
            )
            reports.append(stager.stage(source, dry_run=args.dry_run).as_dict())
    finally:
        repository.close()

    print(json.dumps({"status": "ok", "reports": reports}, indent=2))


if __name__ == "__main__":
    main()
