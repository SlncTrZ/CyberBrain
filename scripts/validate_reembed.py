# SPDX-License-Identifier: MPL-2.0
"""Independently validate a staged re-embedding before any cutover.

Re-reads both the live and staged collections and compares point IDs and
payload digests. Exits non-zero when the stage is incomplete or inconsistent.

Updated: 2026-12-09 12:40
"""

from __future__ import annotations

import argparse
import json

from cyberbrain.core.settings import Settings
from cyberbrain.migrations.reembed import (
    DEFAULT_PAGE_SIZE,
    staging_collection_name,
    validate_staged,
)
from cyberbrain.storage.qdrant import QdrantRepository


def main() -> None:
    # Migration tooling reads Qdrant/embedding settings only; the MCP runtime
    # contract (auth token, quotas) is deliberately not required here.
    settings = Settings()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", action="append", required=True)
    parser.add_argument(
        "--version",
        default=settings.embedding_version,
        help="Target embedding version (default: configured version).",
    )
    parser.add_argument("--page-size", type=int, default=DEFAULT_PAGE_SIZE)
    args = parser.parse_args()

    repository = QdrantRepository(
        base_url=settings.qdrant_url,
        api_key=settings.qdrant_api_key,
    )
    try:
        results = [
            validate_staged(
                repository,
                source=source,
                target=staging_collection_name(source, args.version),
                expected_version=args.version,
                page_size=args.page_size,
            ).as_dict()
            for source in args.source
        ]
    finally:
        repository.close()

    ok = all(result["ok"] for result in results)
    print(json.dumps({"status": "ok" if ok else "invalid", "collections": results}, indent=2))
    raise SystemExit(0 if ok else 1)


if __name__ == "__main__":
    main()
