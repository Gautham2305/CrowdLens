# Runbook

This file tells an operator what to do when an alert fires, and how to deploy, restore and rotate keys.

Each command assumes that you are in the repository on the server, and that this alias exists:

```bash
alias cl='CROWDLENS_SECRETS_DIR=/srv/crowdlens-secrets docker compose --env-file production.env -f docker-compose.prod.yml'
```

Read `cl ps` and `cl logs --since 30m <service>` first. Logs hold no passwords, tokens, email addresses or page text.

## Alerts

| Alert | What it means | What to do |
|---|---|---|
| `ServiceDown` | A process does not answer. | `cl ps`, then `cl logs <service>`. Start it again with `cl up -d <service>`. A process that refuses to start names the wrong setting in its first log lines. |
| `FiguresStale` | Nobody refreshes the figures, so no other alert can be trusted. | Check `maintenance`, then `postgres`. |
| `WorkerLost` | No worker has reported for two minutes. | `cl logs browser-worker`. If memory ran out, lower `MAX_CONCURRENT_BROWSERS`. A new worker continues interrupted runs. Work that a visitor had started is never charged twice. |
| `QueueStalled` | A job has waited more than ten minutes. | If a worker is busy, add another: `cl up -d --scale browser-worker=2`. This needs shared evidence storage (S3) when the workers are on different hosts. |
| `RunsFailing` | At least three runs, and half of all runs, failed in an hour. | Read the failed jobs in the operator console. If all failures have the same cause, stop new runs by turning off the worker. Credits of a failed run return by themselves. |
| `InferenceOverrun` | A model call cost more than was reserved for it. That workspace is paused. | See [Settle a model charge](#settle-a-model-charge). |
| `InferenceHoldAged` | A model call has held money for an hour without a known result. | See [Settle a model charge](#settle-a-model-charge). |
| `PaymentUnreconciled` | A payment event waits for a decision. | Operator console, "Payments that need a decision". "Check" asks Whop for the real payment and grants exactly what was paid. |
| `EvidenceStorageDown` | Evidence cannot be read or written. | Check disk space (`df -h`) or the bucket. Runs stop with a refund and do not lose credits. |
| `EvidenceErrors` | A stored file is missing or differs from its signature. | `mismatch` means that a file changed after the run. Keep the file, restore the right one from the bucket version or the volume snapshot, and find out who changed it. |
| `ApiErrors` | More than 5% of answers are server errors. | `cl logs api`. Search for the `request_id` that the customer sees. |
| `BackupStale` | No verified backup for 26 hours. | `cl logs backup`. Usual causes: a full disk or a wrong backup key. |
| `ChangeLogNotSaved` | The change log is not leaving the database. | `cl exec -u postgres postgres crowdlens-pgbackrest check`. A full backup volume stops this first. |
| `OpenCondition` | A business check found something. The label `code` names it. | See the next table. |

### Business conditions

The operator console lists these under "Alerts", with the workspace that is affected.

| Code | What to do |
|---|---|
| `ledger_mismatch` | Do not correct the balance by hand. Compare the workspace's ledger with its payments. Then use a credit correction, which leaves a record. |
| `billing_pending` | The same steps as `PaymentUnreconciled`. |
| `spend_unresolved`, `spend_overrun` | [Settle a model charge](#settle-a-model-charge). |
| `spend_budget` | The month has used 80% of `MAX_EXPERIMENT_BUDGET_USD`. Raise it on purpose, or let new model calls stop at 100%. |
| `payment_variance` | A payment was granted at another price than the list price. Check the discount in Whop. |
| `queue_delayed`, `worker_lost`, `worker_absent` | The same steps as `QueueStalled` and `WorkerLost`. |
| `runs_failing` | The same steps as `RunsFailing`. |
| `closure_stuck` | A customer closed a workspace and a step does not finish. The detail names the step. Usually a subscription could not be cancelled in Whop: cancel it there, and the next attempt succeeds. |

## Settle a model charge

List the calls that wait:

```bash
cl exec browser-worker python -m backend.app.llm.settle list
```

Find each request in the usage records of the Anthropic console. Then choose one of these.

The provider charged nothing:

```bash
cl exec browser-worker python -m backend.app.llm.settle release <attempt> --reference "<what proves it>"
```

An overrun is real and you understand it:

```bash
cl exec browser-worker python -m backend.app.llm.settle accept <attempt> --reference "<cause>"
```

For a held amount that the provider did charge there is no command. It stays counted against the budget, which is the safe side.

## Stop something now

- One run: the owner presses "Stop run". An operator can call `POST /api/admin/runs/{run}/emergency-kill`, which also cuts its network traffic.
- One load test: "Stop the test", or withdraw the load permission on the project page. Traffic ends within a few seconds.
- All runs: `cl stop browser-worker`. It has 140 seconds to hand its work over.
- All model use at once: disable the key in the Anthropic console. Runs then stop, and unused credits return.

## Deploy

1. Copy the tested revision to the server and build it: `cl build --pull`.
2. Take a backup: `cl exec -u postgres postgres crowdlens-pgbackrest --type=diff backup`.
3. Start it: `cl up -d`. The `migrate` service changes the database first. The API and the worker wait for it.
4. Check `cl ps`. Every service is healthy. Sign in, open an old report and see "The evidence is signed and unchanged since the run."
5. Watch the alerts for 15 minutes.

To go back, start the earlier images. Migrations 020 to 026 add tables, columns, defaults and grants and remove nothing that the earlier release uses, so the earlier release runs on the newer
database. Do not run a downgrade on a database with customers: it deletes what the newer release stored.

## Restore the database

The drill in `backend/tests/test_restore_drill.py` does these steps on a disposable database in every full test run.

1. Stop everything that writes: `cl stop caddy api browser-worker maintenance backup postgres`.
2. Keep the damaged data. Copy the volume `pgdata_prod` before you empty it.
3. Restore to the last good minute, with an empty data folder:

   ```bash
   cl run --rm --no-deps -u postgres --entrypoint crowdlens-pgbackrest postgres --type=time "--target=2026-12-25 09:30:00+00" --target-action=promote restore
   ```

4. Start only the database: `cl up -d postgres`. Wait until it is healthy.
5. Check money and evidence:

   ```bash
   cl run --rm --no-deps maintenance python -m backend.app.orchestrator.verify_restore
   ```

   `"ok": true` means that every ledger adds up, every recorded file is unchanged and every signature is valid.
6. Payments made after the restored minute are missing. The maintenance process asks Whop for the last 35 days once a day and at each start,
   and grants what is missing. Look at "Payments that need a decision" before you open the site again.
7. Start the rest: `cl up -d`.

Evidence files are not in the database backup. With `STORAGE_BACKEND=s3`, switch on versioning for the bucket. With `local`, take a snapshot
of the volume `artifacts_prod` every day. Without either, a lost disk loses the evidence, and reports then say that it is missing.

**Expected loss and time.** The change log leaves the database at least every five minutes, so up to five minutes can be lost. The drill
restores a small database in seconds. Your real time depends on size, so measure it with a copy of production before you promise a number.

## Rotate keys

| Secret | How |
|---|---|
| `session_secret` | Replace the file and restart the API. Everybody signs in again. |
| `whop_webhook_secret`, `whop_api_key`, `google_client_secret`, `anthropic_api_key` | Make the new one at the provider, replace the file, restart the services that use it, then delete the old one at the provider. |
| Database role passwords | Change the password in PostgreSQL with `ALTER ROLE`, put it in the env file, run `prepare_secrets.py` again and restart. |
| `vault_master_key`, `manifest_signing_key` | Never replace the file: old test accounts and signatures would become unreadable. Add a new pair to `ROTATION_KEYS_JSON` in the env file, in the form `{"active":"2027a","keys":{"2027a":{"vault":"<new>","manifest":"<new>"}}}`. Each value has at least 32 characters. Run `prepare_secrets.py` again and restart. New records use the new pair. Old records name their old key and stay readable. |
| `backup_key` | A new key needs a new backup repository. Keep the old key and repository for five weeks. |

**Keep a copy of `backup_key`, `vault_master_key` and `manifest_signing_key` outside the server.** Without the first, no backup can be opened.

## If customer data may have leaked

1. Stop the way in: withdraw the key, or stop the service.
2. Keep logs, the database and the evidence as they are. Take a backup before you change anything.
3. Find out which workspaces are affected. The table `audit_logs` records sign-ins, operator actions and changes to permissions, accounts, webhooks and settings.
4. Ask a lawyer about notice periods. Some laws count in hours from the moment that you knew.
