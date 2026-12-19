# Operational runbook

## Configuration

Use separate persistent paths and a private database network in production:

```bash
export DNOSCANNER_DATABASE__DSN='postgresql://user:password@postgres/dnoscanner'
export DNOSCANNER_ARTIFACT_ROOT='/var/lib/dnoscanner/artifacts'
export DNOSCANNER_VAULT_ROOT='/var/lib/dnoscanner/vault'
export DNOSCANNER_TEMPORAL__ADDRESS='temporal:7233'
```

The CLI applies checksummed migrations under a PostgreSQL advisory lock when it creates the application container. Keep database, artifact store, vault and backup encryption keys under separate access policies.

## Routine health checks

```bash
uv run dnoscanner model doctor
uv run dnoscanner model doctor --probe  # only with an explicitly enabled provider
uv run dnoscanner caido doctor          # when Caido is enabled
uv run dnoscanner outbox dead --limit 100
```

Do not enable provider probes or raw target-data disclosure on a secret lane without an approved provider data policy.

## Backup

Create an encrypted workspace backup and a separate 32-byte key:

```bash
uv run dnoscanner --workspace "$WORKSPACE_ID" backup create \
  --output /secure-backups/workspace.gbbackup \
  --key-output /secure-keys/workspace.key

uv run dnoscanner backup inspect /secure-backups/workspace.gbbackup
uv run dnoscanner backup verify /secure-backups/workspace.gbbackup \
  --key /secure-keys/workspace.key
```

The key is written with mode `0600` and is never printed by the command. Store it separately from the archive. The archive contains encrypted domain state and artifacts, vault references and key fingerprints, extension/config versions and migration checksums. Vault secret envelopes and the vault master key are managed separately.

## Clean-environment restore

1. Provision an empty PostgreSQL database, empty artifact directory and a stopped worker pool.
2. Restore the original vault master key through the key-management procedure into the target vault root. Do not copy it into the backup archive.
3. Point `DNOSCANNER_DATABASE__DSN`, `DNOSCANNER_ARTIFACT_ROOT` and `DNOSCANNER_VAULT_ROOT` to the clean target.
4. Inspect and verify before restore:

```bash
uv run dnoscanner backup inspect /secure-backups/workspace.gbbackup
uv run dnoscanner backup verify /secure-backups/workspace.gbbackup \
  --key /secure-keys/workspace.key
uv run dnoscanner --workspace "$WORKSPACE_ID" backup restore \
  /secure-backups/workspace.gbbackup --key /secure-keys/workspace.key
```

Restore requires matching migration checksums and vault key fingerprint, and an empty target workspace. It rejects unknown future schemas, invalid artifacts and partial targets. Start workers only after restore succeeds and verify that `backup.restored` is present in the audit events. Resume Temporal workflows through their existing workflow IDs and task queues; the automated drill verifies continuation without repeating the completed activity.

If restore fails after writing an immutable artifact but before the database transaction commits, retry after correcting the cause. Content-addressed orphan payloads can later be reconciled by retention without changing domain state.

## Retention

Apply an explicit TTL per artifact role:

```bash
uv run dnoscanner --workspace "$WORKSPACE_ID" --engagement "$ENGAGEMENT_ID" \
  retention apply --rule trace:86400 --rule browser-video:3600
```

Proof, baseline, verification and other non-context evidence are protected. Shared content is retained while another reference exists. Inspect `cleanup.planned`, `cleanup.deleted` and `cleanup.failed` events before reducing retention periods.

## OOB listeners

Register an interaction before injecting its correlation address:

```bash
uv run dnoscanner --workspace "$WORKSPACE_ID" --engagement "$ENGAGEMENT_ID" \
  oob register --kind dns
uv run dnoscanner oob serve --kind dns --host 127.0.0.1 --port 5353 --domain oob.example
uv run dnoscanner oob serve --kind email --host 127.0.0.1 --port 2525 --domain oob.example
uv run dnoscanner oob serve --kind http --host 127.0.0.1 --port 8081
```

DNS uses `workspace.interaction.oob.example` as QNAME. SMTP uses `workspace.interaction@oob.example` as recipient. Keep listeners private or place them behind controlled ingress. Payloads are stored as sensitive evidence; events contain only correlation and lifecycle metadata.

## Outbox incident

1. Inspect `uv run dnoscanner outbox dead`.
2. Confirm the publisher failure and repair credentials/connectivity without copying payload secrets into tickets or logs.
3. Retry a specific event with `uv run dnoscanner outbox retry EVENT_ID`.
4. Watch queue lag and repeated dead-letter events. Stop the relay if poison events continue.

An expired claim cannot be acknowledged by its former owner. A retried dead letter receives a fresh claim and normal idempotency checks.

## Execution uncertainty

For `unknown_outcome`, pause the engagement and reconcile the target before any retry. Use the action ID, executor receipt, connection provenance and existing evidence to determine whether the side effect happened. Do not replay a side-effecting request solely because the client timed out.

## Remote worker incident

Drain the worker through the authenticated management API, stop enrollment/heartbeat, and wait for active leases to expire. Restore or reconnect persistence before restarting workers. Preserve workflow IDs and task queue capability assignments. Cross-workspace denial, expired credentials and revoked principals must be checked before investigating payloads.

## Security incident

Revoke affected sessions and vault references, pause the engagement, disable the affected provider/extension and preserve proof evidence. Rotate the vault key through the key-management procedure rather than placing key material in backup/config files. Review sensitive artifacts, model provider disclosure policy, Caido tokens and OIDC/mTLS audit lineage before resuming.
