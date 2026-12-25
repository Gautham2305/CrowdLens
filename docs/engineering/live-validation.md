# Live validation plan

**Not run.** No step below may start without the owner's written approval of its cost limit. Offline tests show that the
software does what it should with scripted answers. They say nothing about how well real models use unfamiliar sites. This
plan measures that.

## Questions and targets

| Question | Target | Measured as |
|---|---|---|
| Do simulated people reach their goals? | at least 80% | Journeys that two reviewers accept, out of **all** scheduled journeys |
| Are confirmed defects real? | at least 90% | Confirmed findings that match a real defect, out of all confirmed findings |
| Are planned defects found? | at least 80% | Defects found, out of all defects in the inventory |
| Are clean pages left alone? | 0 confirmed defects | Confirmed findings on the clean controls |
| Does everybody get a turn? | 20 of 20 | Seats with at least one decision, per run |

A target is **met** only if the lower end of the 95% interval reaches it. Otherwise publish the measured value with its
interval and say "measured", not "proven". A journey that never started counts as failed. So does a run that broke.

## Applications

Use twelve applications that CrowdLens has never been tuned on. Host them yourself, or get the owner's written permission.

| Group | Number | Purpose |
|---|---|---|
| Development | 3 | May be inspected. Fix problems here. Their numbers are never published |
| Holdout with defects | 7 | One each: shop, booking form, multi-step wizard, documentation site, dashboard, single-page tool, content site |
| Clean controls | 2 | A copy of two holdout applications with every known defect repaired |

Take open-source applications at a fixed release. Somebody who does not work on CrowdLens plants the defects and writes the
inventory: at least 60 defects over the seven holdouts, spread over all nine engines. That person also records real
defects that already exist. The proving-ground pages in this repository are not allowed, because the detectors were built with them.

For each application fix in advance: the release and a digest of its files, the start address, the pages that may be read,
the number of visitors, and what counts as the same defect.

## Steps and cost

The worst case per run is a hard reservation: $0.43 for the site analysis and verification plus $0.20 for each visitor
(`INFERENCE_MICROS_PER_CREDIT=200000`). The gateway refuses a call that does not fit. Reservations count one token per byte,
so the bill should be clearly lower. How much lower is unknown until step 1.

| Step | Runs | Worst case | Go on only if |
|---|---|---|---|
| 1. First contact | 1 run, 3 visitors, own page | $1.03 | The reservation, the receipt and the Anthropic console agree to the cent |
| 2. Full crowd | 1 run, 20 visitors, development | $4.43 | 20 of 20 seats got decisions, no budget or policy stop, signed manifest |
| 3. Development | 3 runs, 10 visitors | $7.29 | No open defect in CrowdLens. Now freeze the code and the plan |
| 4. Holdout | 7 runs, 20 visitors | $31.01 | All seven finished. Do not change any code after this step starts |
| 5. Clean controls | 2 runs, 10 visitors | $4.86 | |
| 6. Repeat | 2 holdouts again, 20 visitors | $8.86 | Shows how much a result changes between equal runs |
| **Total** | **16 runs** | **$57.48** | |

Suggested hard limit for everything: **$60**. A cheaper first decision is steps 1 to 3 for at most **$12.75**.

An older reservation of $0.028880 for one Sonnet call was never settled. Treat it as spent.

Steps 4 and 5 give 160 journeys. If 88% succeed, the simple 95% interval is about 82% to 92%. Journeys on one site
resemble each other, so the scorer also gives an interval that resamples whole applications. Use the wider one. With 60
confirmed findings, 97% must be right before the lower end comes near 90%. Fewer findings give a wider interval, never a better claim.

## Step 1 on your own computer

`scripts/first_run.py` starts step 1 with the keys in `.env`, which it reads and does not change. It uses a database of its own, the
practice site of this repository, 3 credits and a hard limit of $1.03 for everything. The practice site is good enough here, because
this step checks the money and the machinery. It says nothing about quality.

```bash
python scripts/first_run.py
```

After the run, this prints what it did and what it cost:

```bash
python scripts/first_run.py report
```

## Prepare

1. Set up the production-like stack from the [deployment guide](deployment.md) with its own database, keys and store.
2. Give the run its own Anthropic key with a spend limit in the Anthropic console that equals the approved amount. This is a
   second limit that does not depend on CrowdLens.
3. Set `MAX_EXPERIMENT_BUDGET_USD` to the approved amount and `INFERENCE_MICROS_PER_CREDIT=200000`.
4. Write the plan. `journeys` lists one name per visitor.

```json
{"version": 2, "apps": [{
  "id": "shop", "clean": false, "snapshot_sha256": "digest of the application's files",
  "journeys": ["s01", "s02"],
  "labels": [{"id": "SHOP-01", "class": "functional", "tier": "major", "target": "#save", "viewport": "any", "states": ["default"]}]}]}
```

5. Freeze it, and send the digest to somebody who keeps it. After that nobody changes the plan.

```bash
.venv/bin/python -m backend.evals.live_trial freeze plan.json
```

## Run and review

1. Start each run in the product, as a customer does. Export it as JSON.
2. Make the review sheet. It hides engine, severity and verdict, and mixes the order.

```bash
.venv/bin/python -m backend.evals.live_trial sheet plan.json THE_DIGEST shop run.json trial
```

3. Two reviewers answer `trial/shop.sheet.json` separately with the application open beside them. They must not see
   `shop.key.json` or the report. A third person decides where they differ.
4. Score. Every application of the plan must be there, or the tool refuses.

```bash
.venv/bin/python -m backend.evals.live_trial score plan.json THE_DIGEST trial
```

The result gives each rate with its numerator, denominator and both intervals, per application and in total, the recall per
kind and weight of defect, the successes that CrowdLens claimed wrongly, the agreement between reviewers, and the cost.

Add by hand from the run reports: time, memory of the worker, calls and cost per model, decisions per seat, and why journeys ended.

## Stop at once if

- a charge has no reservation, or a reservation has no result after ten minutes
- anything outside the plan's addresses was contacted, or a page changed in a read-only run
- data of one workspace appears in another
- the approved amount is reached

## After it

Publish the date, the version, all rates with intervals and the applications. State that the test covers these applications
and not every website. Keep failed runs in the table. If a target is missed, fix the cause on the development set and repeat
steps 4 and 5 with **new** holdouts. A holdout that somebody has looked at is a development application from then on.
