# Backup and Restore Runbook

CyberBrain holds canonical data in two Qdrant collections plus operational state
in SQLite. This runbook is the operating contract for backing that up and for
proving it can be restored.

## What is protected

| Artifact | Kind | Source |
| --- | --- | --- |
| `cyberbrain_knowledge` | Qdrant snapshot | canonical Knowledge |
| `cyberbrain_episodic` | Qdrant snapshot | canonical Episodic Memory |
| `dream_queue.sqlite` | file copy | Dream job queue |
| `dream_audit.sqlite` | file copy | Run history, gate decisions, writes |
| `dream_reason_tasks.sqlite` | file copy | Reason-task inbox |
| `quotas.sqlite` | file copy | Quota counters |

The generated manifest records `sha256` and size for every file. A backup
without a verified manifest is not a backup.

Not covered: the container image (pin `cyberbrain:<version>`), `.env` /
`docker-compose.yml`, provider credentials, and any collection that is not
canonical. Store those separately; they must never be committed.

## Where the copies live

| Tier | Location | Retention |
| --- | --- | --- |
| Local | `<compose-dir>/cyberbrain-data/backups/<YYYYMMDD-HHMM>`, mounted as `/data/backups` in the container | 7 days |
| Off-host | a share mounted on the deployment host, `<off-host-share>/cyberbrain-backups/<YYYYMMDD-HHMM>` | 7 days |

Off-host copy is best effort: an unmounted share logs `off-host unavailable`
and the local backup still completes.

## Schedule

The deployment host runs one cron entry:

```text
17 2 * * * <deploy-root>/backup-cyberbrain.sh
```

The script writes to `<deploy-root>/backup-cyberbrain.log`. Adjust the hour to
the host timezone and keep it away from the nightly Dream window (`23:50 UTC`).

## Manual backup

```bash
docker exec cyberbrain python -m cyberbrain.backup.main backup /data/backups/$(date +%Y%m%d-%H%M)
```

Success is observable: the command prints a manifest and the directory contains
two `.snapshot` files plus the SQLite copies.

## Verify a backup

```bash
LATEST=$(ls -1d cyberbrain-data/backups/20* | tail -1)
cd "$LATEST" && python3 - <<'PY'
import hashlib, json
from pathlib import Path
manifest = json.loads(Path("manifest.json").read_text())
for entry in manifest["files"]:
    digest = hashlib.sha256(Path(entry["filename"]).read_bytes()).hexdigest()
    print(entry["kind"], entry["source"], "ok" if digest == entry["sha256"] else "MISMATCH")
PY
```

Every line must print `ok`. Cross-check counts against the live deployment with
`points_count` on both canonical collections; a snapshot that is smaller than
the live collection means the backup ran while data was moving, so take another.

## Restore rehearsal (destructive, planned window)

1. Stop every writer:

   ```bash
   docker compose stop cyberbrain dream-worker dream-scheduler dream-route-reasoner
   ```

2. Restore:

   ```bash
   docker exec cyberbrain python -m cyberbrain.backup.main restore \
     /data/backups/<stamp> --confirm-overwrite
   ```

3. Start the stack and verify:

   ```bash
   docker compose start cyberbrain dream-worker dream-scheduler dream-route-reasoner
   curl -sf https://<host>/ready
   ```

4. Check `knowledge_search` / `memory_search` for a known record, confirm the
   Dream queue has no `processing` rows, and record the elapsed time.

Rehearse this at least once before trusting the backup tier. A restore that has
never been executed is an assumption, not a capability.

## Failure handling

| Symptom | Meaning | Action |
| --- | --- | --- |
| `backup FAILED` in the log | Qdrant unreachable or disk full | fix the dependency, then run the manual command |
| `MISMATCH` in verification | corrupt or partially written file | delete that backup directory and retake it |
| off-host copy failed | PC share unmounted or full | remount; local backup is still valid |
| disk > 90% | retention or growth | lower retention, move off-host, never delete the newest backup |

## Acceptance evidence to record

- stamp, size, and file count of the newest backup;
- verification output (all `ok`);
- one restore rehearsal with timestamps and elapsed time;
- live point counts at the time of backup.

Backup coverage is an operational claim. Source code, CI, and a green `/ready`
do not establish it.
