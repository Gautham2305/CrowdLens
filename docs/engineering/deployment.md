# Deployment guide

From an empty server to the first customer. Nothing here has been done yet. Each step that costs money or opens the product to
others is a decision for the owner and is marked **Decide**.

`docker-compose.prod.yml` runs everything on one server. That is enough for the first customers. The limits are under
[Growing](#growing).

## 1. Decide

| Question | Suggestion |
|---|---|
| Where does it run? | One Linux server with 4 processors, 16 GB memory and 100 GB disk in the region of your first customers. Kernel with unprivileged user namespaces |
| Where is evidence kept? | An S3 bucket, private, with versioning and default encryption. The local volume has no second copy |
| How much may models cost each month? | `MAX_EXPERIMENT_BUDGET_USD` covers **all** customers together. At 20 USD, about four full runs can be reserved at the same time or used up in a month. Set it to the credits that you expect to sell times 0.25 USD, plus 0.45 USD for each run |
| May one simulated person be a whole run? | Not at a low price. See [Prices](#prices) |
| Do new customers get free credits? | In production they get none. A free trial costs real model money |
| Who has reviewed the legal pages? | A lawyer: terms, privacy, refunds, retention periods, pictures of customer pages, contracts with Anthropic, Whop, Google and the host |

## 2. Prepare the accounts

**Google Cloud.** Make an OAuth client of type "Web application". Its redirect address is `https://YOUR_DOMAIN/api/auth/google/callback`.
Publish the consent screen, or only test users can sign in.

**Anthropic.** Make a key for production only. Set a monthly spend limit and an alert in the console.

**Whop.** Follow [the Whop document](../WHOP_COMPLIANCE_AND_ONBOARDING.md).

**DNS.** Point `YOUR_DOMAIN` to the server. Ports 80 and 443 must be open, no others except SSH.

## 3. Prepare the server

Install Docker with the compose plugin and Python 3.13. Then, in a copy of the tested revision, make the system call profile of the worker. The script refuses
any other source file than the reviewed one:

```bash
curl -fsSLO https://raw.githubusercontent.com/microsoft/playwright/v1.65.2/utils/docker/seccomp_profile.json
```

```bash
python3 deploy/worker-seccomp.py seccomp_profile.json /srv/worker-seccomp.json
```

Copy your existing `.env` to `production.env` on the server over SSH. Change the values below, and keep the file out of Git and chat.

| Setting | Value |
|---|---|
| `CROWDLENS_DOMAIN`, `APP_BASE_URL`, `API_BASE_URL` | `YOUR_DOMAIN`, and `https://YOUR_DOMAIN` for both addresses |
| `GOOGLE_REDIRECT_URI` | `https://YOUR_DOMAIN/api/auth/google/callback` |
| `ADMIN_EMAILS` | Your Google address |
| `INFERENCE_MICROS_PER_CREDIT` | `200000`. Less than `193000` cannot start a run and is refused |
| `MAX_EXPERIMENT_BUDGET_USD` | Your answer from step 1 |
| `TARGET_SECCOMP_PROFILE` | `/srv/worker-seccomp.json` |
| `STORAGE_BACKEND` and the `S3_` settings | `s3` and your bucket |
| `ALERT_RECEIVER_URL` | The address of your alert channel |
| `WHOP_ENV` | `sandbox` at first, together with `ALLOW_SANDBOX_BILLING=true` |
| `CROWDLENS_BIND_IP` | `127.0.0.1` until step 6 |

Write one file per secret. The script prints names and never values, and it lists what is missing:

```bash
python3 scripts/prepare_secrets.py --env-file production.env --out /srv/crowdlens-secrets
```

**Copy `backup_key`, `vault_master_key` and `manifest_signing_key` to a safe place outside the server now.**

| Secret | Read by |
|---|---|
| `postgres_*_password`, `migration_database_url`, `backup_key` | Database, migration, backup |
| `database_url`, `database_auth_url`, `database_billing_url`, `database_platform_url` | API (the first also worker and maintenance) |
| `database_admin_url` | Worker, maintenance |
| `session_secret`, `google_client_secret`, `whop_webhook_secret`, `whop_client_secret` | API |
| `whop_api_key` | API, maintenance |
| `anthropic_api_key`, `google_crux_api_key` | Worker |
| `vault_master_key`, `manifest_signing_key`, `rotation_keys_json`, `s3_access_key_id`, `s3_secret_access_key` | API, worker, maintenance |
| `metrics_token` | API, Prometheus |
| `alert_webhook_url`, `alert_receiver_url` | Maintenance, Alertmanager |

## 4. Start

```bash
alias cl='CROWDLENS_SECRETS_DIR=/srv/crowdlens-secrets docker compose --env-file production.env -f docker-compose.prod.yml'
```

```bash
cl build --pull
```

```bash
cl up -d
```

```bash
cl ps
```

Every service must be healthy, and `migrate` must have ended with 0. A process that refuses to start names the wrong setting in
its log. Use an SSH tunnel to reach the site while the ports are closed.

## 5. Accept it, in this order

Write down the date and the result of each line. Stop at the first that fails.

| # | Test | Passed when |
|---|---|---|
| 1 | CI on the pull request | All jobs are green, including the four images, Firefox and WebKit. CI has never run on this version |
| 2 | Sign in with two Google accounts | Each sees only its own workspace |
| 3 | Restore drill on a **copy** (runbook, "Restore the database") | `verify_restore` prints `"ok": true`. Note the time |
| 4 | Store evidence in the real bucket: `CROWDLENS_TEST_S3=<endpoint>` with `backend/tests/test_object_store.py` and a test bucket | The tests pass. So far they ran against an imitation of S3 |
| 5 | Send a test alert | Your phone rings |
| 6 | Kill the worker in the middle of a run | The run continues on the new worker, and nobody pays twice |
| 7 | The Whop sandbox, all lines of [its checklist](../WHOP_COMPLIANCE_AND_ONBOARDING.md#test-in-the-sandbox) | The ledger and Whop agree after each |
| 8 | **Decide:** [live validation](live-validation.md) steps 1 to 3, at most 12.75 USD | See there |
| 9 | **Decide:** [live validation](live-validation.md) steps 4 to 6 | Only measured rates may appear on the website |
| 10 | A penetration test by somebody else, with written permission for the staging address | No open high or critical finding |
| 11 | Load on the API of the staging address | The answer times that you want to promise, with 5 times the expected users |

## 6. Open

1. Finish the lawyer's changes to the legal pages.
2. Switch Whop to production as its document says, with new keys and `ALLOW_SANDBOX_BILLING=false`.
3. Buy the cheapest pack with your own card, check the ledger, and refund it.
4. Set `CROWDLENS_BIND_IP=0.0.0.0` and run `cl up -d`.
5. Invite three to five customers first. Look at the operator console every day. Open to everybody after two weeks without an open alert.
6. After a month without a certificate problem, set `HSTS_MAX_AGE=31536000`.

## Update and go back

The runbook has both, under "Deploy". An update first needs a green CI run and a backup.

## Prices

The fixed part of a run is the analysis by Opus and the verification. So the smallest runs are the least profitable. This table uses the
**worst case** that the budget allows. The real cost should be lower, and nobody has measured it yet. Payment fees and the server come on top.

| Product | One credit earns | People per run at which the worst case is covered |
|---|---|---|
| Builder, 49 USD, 120 credits | 0.408 USD | 3 |
| Pro, 149 USD, 400 credits | 0.373 USD | 3 |
| Agency, 349 USD, 1000 credits | 0.349 USD | 3 |
| Pack of 100, 29 USD | 0.290 USD | 5 |
| Pack of 500, 119 USD | 0.238 USD | 12 |

After live validation step 3, put the measured cost in this table and choose: a minimum of three people per run, a higher price for the pack
of 500, or a lower allowance. **Decide** before you sell.

## Growing

- **More runs at once:** one worker with `MAX_CONCURRENT_BROWSERS=1` does one browser at a time. Give a worker 4 GB of memory for each. Add workers with
  `--scale browser-worker=2`. Workers on several servers need the S3 store.
- **More requests:** the API holds no state that a second copy would miss, except the request limits, which each copy counts alone.
- **A database that must not fail:** this setup has one database. A server failure means a restore, and up to five minutes of lost data. A
  managed PostgreSQL 16 with a standby is the next step. It must support the roles in `deploy/postgres-roles.sql`.
- **Not measured yet:** the largest number of customers, runs per hour, and time to restore a large database. Do not promise numbers.

## After the first customers

| When | What |
|---|---|
| First month | Weekly look at cost per credit, failed runs, refunds, and the disputed findings that customers marked as wrong |
| Second month | Second live validation with new holdouts. A managed database if somebody depends on it |
| Third month | Look at which specialist findings customers fix. Improve these. Drop what nobody uses |
