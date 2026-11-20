# CrowdLens Build Progress

## Status: Complete & Verified (W0–W10 Delivered)

### Workstream Checklist
- [x] **W0**: `.gitignore`, `git init -b main`, `.env.example`, portable toolchain (`venv`, PostgreSQL 16.16 running on port 5433, `k6 v2.4.0`, Playwright Chromium/Firefox/WebKit, Node `axe-core` + `lighthouse`)
- [x] **W1**: `pyproject.toml`, `config.py`, SQLAlchemy + Alembic `001_initial_schema` with forced PostgreSQL RLS, Proving Ground (`/saas`, `/shop`, `/book`, `/heldout/clinic`) + 37 primary & 10 held-out defects
- [x] **W2**: Network egress proxy (SSRF/DNS pinning/Connection:close/idempotent scope/kill switch), race-free `BoundedBrowserPool` (active-context-aware recycling) + HAR scrubbing, AX+DOM+SoM perception filter, Action Policy Gate, AES-256-GCM vault & redactor, crash-safe replay
- [x] **W3**: Provider-independent `LLMGateway` (Claude Haiku 5.5 + Sonnet 5.5, prompt caching, `$20` DB-persisted cap, OpenAI/Gemini adapters, cassettes), App Intelligence bounded explorer & evidence-cited `AppBrief`
- [x] **W4**: Application-agnostic pairwise Persona generator (1–20 + dynamic Instant Audit), mechanical behavior enforcement, cognitive loop, measured affect & KLM time, Persona Interview
- [x] **W5**: All 9 Testing Engines (Functional, Usability, Accessibility, Responsive, Cross-Browser, Performance, Sandbox Payments with 100% live-key refusal, Authorized Load/k6 with `<3s` kill switch, Passive Security Hygiene)
- [x] **W6**: Content-addressed SHA-256 `EvidenceStore`, signed manifests, 3× zero-LLM Replay, Evidence Judge, TF-IDF Deduplication, Severity Rubric, Exporters (Playwright `.spec.ts`, `k6`, PDF/HTML, SARIF, JUnit, CSV, JSON), Runner, FastAPI routes & CLI
- [x] **W7**: Google OAuth 2.0 PKCE + JWKS, Domain Verification (DNS/well-known/meta), Whop Commercial Billing (sole initial MoR) & `ws_` Standard Webhooks + double-grant guard + Credit Ledger, Postgres Durable Job Queue + Cron + Inbound SMTP Inbox
- [x] **W8**: Precision Observatory UI (`apps/web/`, Next.js 16 + React 19, all 19 routes, `@xyflow/react`, ECharts, Motion, WCAG 2.1 AA dark/light tokens, flat-config ESLint `eslint.config.mjs`)
- [x] **Checkpoint B**: Playwright E2E + `axe-core` WCAG 2.1 AA audit (0 critical/serious violations across desktop/tablet/mobile & dark/light themes, 0 React hydration warnings) + visual QA inspection & refinements
- [x] **W9**: Full per-engine accuracy benchmark (`backend/evals/latest_benchmark_report.json`) + genuine 20-agent batched simulation (`20/20` completed, `0` crashes, `0` pointer events on `keyboard_only`/`ax_tree_probe`)
- [x] **W10**: Commercial VPS production Docker/Caddy config (`Dockerfile.*`, `docker-compose.prod.yml`, `Caddyfile`), GitHub Actions CI (`.github/workflows/ci.yml`), full `README.md`, automated secret scan (`scripts/secret_scan.py`), fresh-clone verification, and private GitHub delivery to `https://github.com/Gautham2305/CrowdLens`

### Remaining Founder External Credentials (`.env`)
- `ANTHROPIC_API_KEY` (live Claude Haiku 5.5 / Sonnet 5.5 reasoning)
- `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` (live Google OAuth sign-in)
- `WHOP_API_KEY` / `WHOP_WEBHOOK_SECRET` / `WHOP_COMPANY_ID` / `WHOP_APP_ID` / `WHOP_CLIENT_ID` / `WHOP_CLIENT_SECRET` (live Whop sandbox & commercial production checkout)
- Optional: `GOOGLE_CRUX_API_KEY`, Cloudflare R2 credentials (`S3_*`) for production VPS object storage.
