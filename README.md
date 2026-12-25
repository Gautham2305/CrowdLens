# CrowdLens

CrowdLens opens a web application the way a group of different people would, and reports what stops them.

You enter an address and prove that the site is yours. CrowdLens explores it, gives up to 20 simulated people each a goal
of their own, and runs nine kinds of checks beside them. The report separates what was independently confirmed from what
was only seen once, and names what could not be checked.

**Status: feature complete offline, not deployed.** No live model run, real payment or deployment has been made with this
version. [The acceptance matrix](docs/engineering/acceptance-matrix.md) shows what is proven and what is still open.

## How a run works

```mermaid
flowchart LR
    U["Web application (Next.js)"] --> API["API (FastAPI)"]
    API --> PG[("PostgreSQL 16<br>row rules, queue, ledger")]
    PG --> W["Worker"]
    W --> B["Isolated browsers"]
    B --> P["Egress proxy<br>checks each address and effect"]
    P --> T["The customer's site"]
    W --> L["Model gateway<br>reserve, call, settle"]
    W --> E["Evidence store<br>signed manifest"]
    M["Maintenance"] --> PG
    M --> WH["Whop"]
```

1. **Understand.** A crawler reads pages, dialogs, tabs and panels. Opus reads what the crawler recorded and assigns goals
   that fit the site. It can only combine steps that were seen.
2. **Act.** Each simulated person has a device, an input method and limits such as zoom or keyboard only. Haiku takes
   routine steps. Sonnet takes over hard goals and recovery.
3. **Check.** Nine specialists look at function, usability, accessibility, layout, browsers, speed, payments, load and
   security headers.
4. **Verify.** A separate set of checks opens the same element again in a fresh browser. Only its signed verdict makes a
   finding "confirmed". A detector that repeats itself does not.
5. **Report.** Confirmed defects, candidates, advice and limits are listed apart, with steps, evidence and a test that
   fails until the defect is fixed.

The models propose. Ordinary code decides what may be opened, pressed, spent, charged and called confirmed.

## What keeps a customer's site safe

- A run is read-only unless the owner allows more. The network guard judges each request by its effect, not by the
  text on a button.
- Only the owner can choose what may be read, and only after proving ownership.
- Page text cannot give orders. A test model that obeys every order on a page still cannot leave its action list.
- A stored test account may send its sign-in form once. Nothing else on the site can be submitted.
- Contact data is replaced before a prompt, evidence or a log is written. Pictures of pages are not stored. A workspace can
  turn on small masked pictures of confirmed defects.
- Load tests need a current proof of ownership and a signed permission, and stop within seconds.

## What it does not do

- Simulated people are not a replacement for tests with real people, and the accessibility checks are not a screen reader.
- Single sign-on, one-time codes and robot checks are not supported, and never bypassed.
- Speed is measured in a lab. Field data appears beside it if Google publishes some for the site.
- A signed-in run stores no pictures and skips Lighthouse.

## Measured so far

<!-- BENCHMARK -->
**This version has not been measured with real models or on websites that it does not know. The [live validation
plan](docs/engineering/live-validation.md) describes that test.**

What exists is a regression check without a model, on pages that we wrote ourselves and tuned the detectors with
(2026-12-25, full result in [`latest_benchmark_report.json`](backend/evals/latest_benchmark_report.json)):

| Pages | Planted defects | Testable without a model and with one browser | Found | Of these, confirmed | False alarms, also on the clean copies |
|---|---|---|---|---|---|
| Shop, booking and software site | 32 | 23 | 22, and 1 as advice | 13 | 0 |
| Clinic site, looked at since | 7 | 5 | 5 | 3 | 0 |

It shows that the detectors work and that a change did not break them. It is not evidence for a site that CrowdLens has never seen.
<!-- /BENCHMARK -->

An earlier version of this file claimed 67.6% recall and 100% precision. Those figures were wrong: about nine of the
"planted" defects never existed, the "clean" pages had real defects, matching went by words in a title, and false alarms on
clean pages did not count. The scorer, the answer key and the pages were corrected.

## Run it on your computer

You need Python 3.13, Node.js 22 and PostgreSQL 16. For load tests you also need `k6`.

Create your settings once. If you already have a `.env`, keep it and compare it with `.env.example`.

```bash
cp -n .env.example .env
```

Start the database:

```bash
docker compose up -d postgres
```

Install the backend and create the tables:

```bash
python3.13 -m venv .venv && .venv/bin/pip install --require-hashes -r requirements/dev.lock
```

```bash
.venv/bin/python -m playwright install chromium firefox webkit
```

```bash
.venv/bin/alembic upgrade head
```

Start the API, which also runs the worker on a development computer:

```bash
.venv/bin/uvicorn backend.app.main:app --host 127.0.0.1 --port 8000
```

Start the web application in a second terminal, then open http://localhost:3000:

```bash
npm ci --prefix packages/node-engines && npm ci --prefix apps/web && npm run dev --prefix apps/web
```

On Windows, use `.venv\Scripts\` instead of `.venv/bin/`, and `scripts/pg_local.ps1` if you have no Docker.

## Test it

The tests need Linux and root, because each group runs in a network of its own with a disposable database. They never use
your `.env` or a real provider.

The whole backend suite in four groups:

```bash
sudo scripts/test_stack.sh shards 4
```

The whole product in a browser, with a real API, worker and database and scripted model answers:

```bash
npm run build --prefix apps/web && sudo scripts/e2e.sh
```

Lint, types and the secret scan:

```bash
.venv/bin/ruff check backend scripts deploy && .venv/bin/pyright backend/app && python3 scripts/secret_scan.py
```

## Deploy it

[The deployment guide](docs/engineering/deployment.md) goes from an empty server to the first customer. [The
runbook](docs/engineering/runbook.md) says what to do when an alert fires.

## Documents

| | |
|---|---|
| [Acceptance matrix](docs/engineering/acceptance-matrix.md) | 131 findings and 90 criteria, each with its proof or what is missing |
| [What is proved, for a résumé](docs/engineering/achievements.md) | Claims that hold today, and claims that do not hold yet |
| [Audit](docs/engineering/audit.md) | What a fresh review of the whole system found and what was fixed |
| [Data and privacy](docs/engineering/data.md) | What is stored, where, for how long, and who receives it |
| [Live validation plan](docs/engineering/live-validation.md) | How to measure real accuracy, with a hard cost limit |
| [Deployment guide](docs/engineering/deployment.md) | Steps, tests and decisions before the first sale |
| [Runbook](docs/engineering/runbook.md) | Alerts, restore, key rotation |
| [Whop](docs/WHOP_COMPLIANCE_AND_ONBOARDING.md) | Payments, plans and store rules |
