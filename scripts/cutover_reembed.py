# SPDX-License-Identifier: MPL-2.0
"""Cut a validated re-embedding over to the canonical collection name.

Qdrant cannot rename a collection, so the last step is: validate the stage,
delete the canonical name, copy the staged vectors into it, verify again, then
drop the stage. Writers must be stopped first (`docker compose stop cyberbrain
dream-worker dream-scheduler dream-route-reasoner`) so nothing writes between
the delete and the copy.

Without ``--confirm`` the script only prints the plan.

Updated: 2026-12-09 12:40
"""

from __future__ import annotations

import argparse
import json

from cyberbrain.core.settings import Settings
from cyberbrain.migrations.reembed import (
    DEFAULT_PAGE_SIZE,
    copy_collection,
    staging_collection_name,
    validate_staged,
)
from cyberbrain.storage.qdrant import QdrantRepository


def _cutover_once(
    repository: QdrantRepository,
    *,
    source: str,
    version: str,
    page_size: int,
    confirmed: bool,
) -> dict:
    stage = staging_collection_name(source, version)
    pre = validate_staged(
        repository, source=source, target=stage,
        expected_version=version, page_size=page_size,
    )
    if not pre.ok:
        return {
            "source": source,
            "stage": stage,
            "status": "refused",
            "reason": "staged collection did not validate",
            "validation": pre.as_dict(),
        }
    if not confirmed:
        return {
            "source": source,
            "stage": stage,
            "status": "planned",
            "steps": [
                f"delete canonical collection {source!r}",
                f"create {source!r} with the staged vector size",
                f"copy {stage!r} -> {source!r}",
                "re-validate copied data",
                f"drop staging collection {stage!r}",
            ],
            "validation": pre.as_dict(),
        }

    # The canonical name must be empty before the copy: Qdrant cannot rename a
    # collection, and copying into a live one would mix both vector spaces.
    repository.delete_collection(source)
    copied = copy_collection(repository, source=stage, target=source, page_size=page_size)
    post = validate_staged(
        repository, source=stage, target=source,
        expected_version=version, page_size=page_size,
    )
    if not post.ok or copied != pre.compared:
        return {
            "source": source,
            "stage": stage,
            "status": "failed",
            "reason": "post-copy validation failed; restore from snapshot",
            "copied": copied,
            "validation": post.as_dict(),
        }
    repository.delete_collection(stage)
    return {
        "source": source,
        "stage": stage,
        "status": "cutover",
        "copied": copied,
        "validation": post.as_dict(),
    }


def main() -> None:
    # Migration tooling reads Qdrant/embedding settings only; the MCP runtime
    # contract (auth token, quotas) is deliberately not required here.
    settings = Settings()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", action="append", required=True)
    parser.add_argument("--version", default=settings.embedding_version)
    parser.add_argument("--page-size", type=int, default=DEFAULT_PAGE_SIZE)
    parser.add_argument(
        "--confirm",
        action="store_true",
        help="Actually delete the canonical collections and copy staged vectors.",
    )
    args = parser.parse_args()

    repository = QdrantRepository(
        base_url=settings.qdrant_url,
        api_key=settings.qdrant_api_key,
    )
    try:
        results = []
        for source in args.source:
            result = _cutover_once(
                repository,
                source=source,
                version=args.version,
                page_size=args.page_size,
                confirmed=args.confirm,
            )
            results.append(result)
            if result["status"] == "refused":
                break
    finally:
        repository.close()

    failed = any(result["status"] in {"refused", "failed"} for result in results)
    print(json.dumps({"status": "error" if failed else "ok", "collections": results}, indent=2))
    raise SystemExit(1 if failed else 0)


if __name__ == "__main__":
    main()
