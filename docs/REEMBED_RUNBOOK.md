# Re-embedding Runbook

Changing the embedding model means changing the vector space of both canonical
collections. CyberBrain refuses to serve a collection whose stored
`embedding_version` does not match the configured one (startup drift guard), so
this is a planned migration, not a config edit.

Scope: `cyberbrain_knowledge` and `cyberbrain_episodic`. Dreaming is unaffected —
it reads Episodes and writes through Knowledge Evolution; it must be stopped
during the cutover window, not migrated.

## When this is needed

- `CYBERBRAIN_EMBEDDING_MODEL`, `_DIMENSION`, or `_VERSION` changes;
- the embedding runtime is replaced by a different model family;
- you are recovering from a mixed vector space (the guard reports drift on
  startup).

Renaming `_VERSION` alone does **not** make old vectors valid: it must describe
the model that actually produced them.

## Properties the tooling guarantees

- staging never writes to the canonical collection;
- point IDs, payloads, and (after cutover) vectors are preserved verbatim;
- the only payload value that changes is `embedding_version`;
- staging is resumable through a checkpoint; a crash costs the current page;
- validation re-reads both collections and compares payload digests, so an
  incomplete stage fails instead of passing on bookkeeping;
- a point without stored `content` fails the run: nothing is dropped, invented,
  or silently skipped.

## 1. Prepare

1. Freeze writes to the deployment (recommended, not required for staging):
   snapshot Qdrant and note the point counts.
2. Set the target identity in the environment that runs the tooling:

   ```bash
   CYBERBRAIN_EMBEDDING_MODEL=<new model>
   CYBERBRAIN_EMBEDDING_DIMENSION=<new dimension>
   CYBERBRAIN_EMBEDDING_VERSION=<new label>
   ```

3. Confirm the embedding runtime answers at the new dimension. `reembed_stage`
   probes it before touching anything.

## 2. Stage

```bash
python scripts/reembed_stage.py \
  --checkpoint /data/reembed-checkpoint.json \
  --source cyberbrain_knowledge \
  --source cyberbrain_episodic
```

This writes `<collection>__reembed_<fingerprint>` (fingerprint = first 8 hex of
`sha256(version)`). Re-run the same command after any interruption; the
checkpoint makes it resume instead of restarting. Staging is read-only with
respect to the canonical collections, so the service keeps serving the old
vectors meanwhile.

Budget: one embedding call per point plus one batched upsert per page
(`--page-size`, default 128, max 256).

## 3. Validate (required)

```bash
python scripts/validate_reembed.py \
  --source cyberbrain_knowledge \
  --source cyberbrain_episodic
```

Exit code 0 means: same point-ID set, identical payload digests (ignoring
`embedding_version`), every staged point carries the new version, counts match.
Any other result enumerates the failing IDs. **Do not proceed on a non-zero
exit.**

## 4. Cut over

```bash
# Stop every writer for the duration of the window.
docker compose stop cyberbrain dream-worker dream-scheduler dream-route-reasoner

python scripts/cutover_reembed.py --source cyberbrain_knowledge --source cyberbrain_episodic
# prints the plan only; re-run with --confirm to execute
python scripts/cutover_reembed.py --source cyberbrain_knowledge --source cyberbrain_episodic --confirm
```

Per collection, with `--confirm`, the script:

1. re-validates the stage (refuses otherwise);
2. deletes the canonical collection (Qdrant cannot rename);
3. recreates it at the staged vector size and copies ID/vector/payload;
4. re-validates copied data against the stage;
5. drops the stage collection.

Qdrant operations are per-collection: minimal downtime is achieved by staging
both collections first, then running the cutover window over both. Keep the
window short and monitored; nothing else should write during it.

## 5. Post-cutover checks

```bash
docker compose start cyberbrain dream-worker dream-scheduler dream-route-reasoner
curl -sf https://<host>/ready
```

- startup must pass the drift guard (it samples both collections);
- `knowledge_search` and `memory_search` return results for known content;
- point counts match the pre-migration snapshot;
- the run is complete when only the two canonical collections exist
  (`__reembed_*` staging names removed).

Record the evidence (counts, validation output, window start/end, version
before/after) in the project log.

## Rollback

Rollback is restore, not re-run:

1. stop the writers again;
2. restore the Qdrant snapshot taken in step 1;
3. revert `CYBERBRAIN_EMBEDDING_*` to the previous identity;
4. start the writers and confirm `/ready`.

A staged collection that was never cut over can simply be deleted; the canonical
data was never touched.

## Failure modes

| Symptom | Meaning | Action |
| --- | --- | --- |
| `has no stored content to re-embed` | a point cannot be re-embedded faithfully | resolve that point explicitly; do not skip it |
| `checkpoint belongs to a different source/target/version` | stale checkpoint | confirm the earlier stage is abandoned, then remove the file |
| `payload_mismatch:<id>` | staged payload differs from canonical | investigate before cutover; never force it |
| `count_mismatch` | stage incomplete or duplicate IDs | re-run staging; validation is authoritative |
| guard still fails after cutover | a collection was not re-embedded | run this runbook for that collection |
