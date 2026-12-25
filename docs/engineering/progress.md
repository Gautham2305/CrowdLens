# Progress

For whoever continues this work. Update it with each push. What can be said about the work in public is in [achievements.md](achievements.md).

| Stage | State |
|---|---|
| 4A Security, tenants, money, execution | Done offline |
| 4B Site understanding and goals | Done offline. Quality with real models unknown |
| 4C Nine specialists | Done offline |
| 4D Evidence and reports | Done |
| 4E Operation | Done. The four images are built, started and scanned in CI |
| 4F Working frontend and browser tests | Done |
| 5 Fresh audit | Done as a self-review, see [audit.md](audit.md) |
| 6 Live validation | Prepared, **not run**. Needs an approved cost limit |
| 7 Design and landing page | Done. Not yet seen by a designer or by customers |
| 8 Deployment | Prepared, **not done**. Needs the owner's accounts and decisions |

## How to check a change

```bash
sudo scripts/test_stack.sh shards 4
```

```bash
npm run build --prefix apps/web && sudo scripts/e2e.sh
```

```bash
.venv/bin/ruff check backend scripts deploy && .venv/bin/pyright backend/app && python3 scripts/secret_scan.py
```

## Rules that must stay

- No paid model call, real payment, deployment or merge without the owner's approval of exactly that.
- No evaluation page, route or answer in product code. The scorers import nothing from the product.
- A failed or skipped journey stays in the denominator.
- The database only moves forward. An earlier release must run on the newer database.
- Private audit files, evidence and secrets never enter Git. The repository is public.
