# CrowdLens

**Autonomous Application Intelligence, Virtual User Population & Full-Stack Testing Platform**

CrowdLens takes any web application URL, automatically discovers its pages, features, workflows, and target audiences, synthesizes up to 20 application-specific, mechanically constrained virtual user personas, and runs **9 specialized testing engines** with cryptographically signed evidence bundles.

---

## Architecture Overview

```mermaid
flowchart LR
    U["Web Observatory (Next.js 16 + React 19)"] -->|"Same-origin /api proxy"| API["FastAPI Modular Monolith"]
    API -->|"Forced RLS + SKIP LOCKED Queue"| PG[("PostgreSQL 16")]
    API -->|"Whop API + ws_ Signed Webhooks"| WHOP["Whop Commercial Billing"]
    API -->|"OAuth 2.0 PKCE + JWKS"| GOOG["Google Sign-In"]
    PG --> WORKER["Isolated Browser Worker Pool (Playwright + k6 + axe + Lighthouse)"]
    WORKER -->|"Pinned DNS + SSRF Guard + Kill Switch"| PROXY["Local Egress Proxy"]
    PROXY --> TARGET["Customer Target App (Observe / Standard / Sandbox / Load)"]
    WORKER -->|"Claude Haiku 5.5 / Sonnet 5.5 + Spend Cap"| LLM["Provider-Independent LLMGateway"]
    WORKER -->|"Content-Addressed SHA-256 + HMAC Manifest"| STORE["Evidence Store (Local / Cloudflare R2)"]
```

---

## Core Capabilities

### 1. Application Intelligence & Dynamic Virtual Users
- **Bounded Graph Discovery:** Crawls reachable application states, extracts DOM/AX-tree fingerprints, detects frameworks, auth flows, checkout/payment gateways, and bot challenges (never bypassing CAPTCHAs or anti-bot walls).
- **Evidence-Cited `AppBrief`:** Every inferred purpose, workflow, and audience segment is validated against literal quotes observed in captured state text—hallucinated citations are automatically rejected.
- **Pairwise Mechanically Constrained Personas (1–20):** Generates application-specific personas varying device viewport (`390px`–`1440px`), input modality (`pointer`, `touch`, `keyboard_only`, `ax_tree_probe`), reading speed, proficiency, domain expertise, patience budget, risk aversion, and vision emulation (`zoom_200`, `deuteranopia`, `reduced_motion`).
  - *Honest Epistemology:* `ax_tree_probe` is explicitly labeled as an **Accessibility-Tree-Only Perception Probe** (structured AX tree with zero vision payloads) and is never misrepresented as equivalent to real screen readers (NVDA/JAWS/VoiceOver) or human assistive-technology testing.
  - All behavioral metrics carry a `Synthetic Behavioral` provenance badge, distinct from `Measured`, `Reproduced`, `Observed`, and `Human / Field` telemetry.

### 2. Nine Genuine Testing Engines
1. **Functional Reliability:** Uncaught JS exceptions, HTTP 4xx/5xx failures, dead clicks, broken assets, double-submit regressions.
2. **Usability, UX & Friction:** Step funnels, abandonment hotspots, frustration curves, KLM modeled human timing, and grounded Persona Interviews.
3. **Accessibility & Keyboard Navigation:** `axe-core` WCAG 2.1 AA audits on every discovered state, real Tab-order focus trap detection, skip-link & visible focus checks, plus `ax_tree_probe` perception evaluation.
4. **Responsive & Visual Geometry:** Mobile (`390×844`), Tablet (`768×1024`), and Desktop (`1440×900`) overflow detection, touch-target sizing, and `elementFromPoint` CTA occlusion verification.
5. **Cross-Browser Differential:** Automated execution across **Chromium, Firefox, and WebKit** via Playwright to isolate engine-specific console/layout failures.
6. **Performance & Field Telemetry:** Lab Core Web Vitals (`TTFB`, `FCP`, `LCP`, `CLS`, `INP/TBT`), headless **Google Lighthouse** audits, and optional **Chrome UX Report (CrUX)** real-user field data (clearly badged *Human / Field* when available, or *Unavailable* for private origins).
7. **Sandbox Payments & Billing:** Multi-provider customer payment detection (Stripe, Whop, Dodo, Paddle, Razorpay, PayPal), pricing consistency verification, decline recovery checks, entitlement checks, dark-pattern cancellation step audits, and **100% hard refusal** on live production payment keys (`pk_live_`, production checkout URLs).
8. **Authorized Load & Scalability (k6):** HAR-to-k6 compilation locked to verified primary origins, concurrent real-browser UX degradation probe under protocol load, and a `< 3s` **Emergency Kill Switch** gated by Domain Verification + Sandbox Attestation + Signed Load Authorization window.
9. **Passive Security & Privacy Hygiene:** Security response headers (`CSP`, `X-Frame-Options`, `HSTS`, `X-Content-Type-Options`), insecure cookie flags (`HttpOnly`, `SameSite`), exposed `.js.map` source maps, URL query secret leaks, and indirect prompt-injection payload detection.

### 3. Evidence Integrity & Eight Export Formats
- Content-addressed SHA-256 artifact storage (screenshots, HAR traces scrubbed of credentials, video recordings, Playwright traces) with HMAC-SHA256 signed run manifests and tamper verification.
- Zero-LLM 3× deterministic replay verification, TF-IDF finding deduplication, independent Severity vs. Confidence scoring, and baseline regression diffing.
- One-click exports: **Executive PDF**, **Standalone HTML**, **Playwright (`.spec.ts`)**, **k6 Load (`.js`)**, **SARIF 2.1.0**, **JUnit XML**, **CSV**, and **Full JSON**.

### 4. Commercial Platform Foundations
- **Authentication:** Google OAuth 2.0 PKCE + JWKS verification, `HttpOnly` SameSite session cookies, and GDPR permanent account erasure (`DELETE /api/auth/account`).
- **Tenant Isolation:** PostgreSQL 16 `FORCE ROW LEVEL SECURITY` on all 23 tenant tables with a non-superuser `crowdlens_app` role (`NOSUPERUSER NOBYPASSRLS`) and AES-256-GCM per-org credential vault.
- **Commercial Billing (Whop):** Whop is CrowdLens's primary and sole initial commercial payment provider via `BillingProvider` abstraction (`WhopBillingProvider`), supporting recurring subscriptions, one-time credit packs, `ws_` Standard Webhooks HMAC verification with replay & double-grant protection, double-entry credit ledger, refund revocation, and Whop Marketplace account linking. See [docs/WHOP_COMPLIANCE_AND_ONBOARDING.md](docs/WHOP_COMPLIANCE_AND_ONBOARDING.md).
- **LLM Cost Control:** Verified Anthropic models (`claude-haiku-5-5` fast default, `claude-sonnet-5-5` bounded escalation) with prompt caching and DB-persisted hard spending caps (`$20.00` global experimentation cap, `$4.50` per-run ceiling).

---

## Local Development Setup (Windows / Linux / macOS)

### Prerequisites
- Python 3.13+
- Node.js 22+
- PostgreSQL 16 (portable local script included for Windows in `scripts/pg_local.ps1`, or via `docker-compose.yml`)
- Grafana `k6` binary (or installed via Docker worker image)

### 1. Configure Environment
```bash
cp .env.example .env
```
Populate the external credentials you intend to activate in `.env`:
- **Anthropic LLM:** `ANTHROPIC_API_KEY` (optional for local deterministic/test runs; required for live Claude Haiku 5.5 / Sonnet 5.5 reasoning)
- **Google OAuth:** `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `GOOGLE_REDIRECT_URI`
- **Whop Sandbox / Production:** `WHOP_ENV=sandbox`, `WHOP_API_KEY`, `WHOP_WEBHOOK_SECRET`, `WHOP_COMPANY_ID`, `WHOP_APP_ID`, `WHOP_CLIENT_ID`, `WHOP_CLIENT_SECRET`, and `WHOP_PLAN_MAP_JSON`
- **Cryptographic Secrets:** Generate 32+ byte random hex strings for `SESSION_SECRET`, `VAULT_MASTER_KEY`, and `MANIFEST_SIGNING_KEY`

### 2. Backend Setup & Database Migrations
```bash
python -m venv .venv
# Windows: .venv\Scripts\activate | Linux/macOS: source .venv/bin/activate
pip install -e ".[dev]"
playwright install chromium firefox webkit
alembic upgrade head
```

### 3. Node Engines (`axe-core` & `lighthouse`) & Frontend
```bash
cd packages/node-engines && npm ci
cd ../../apps/web && npm ci
```

### 4. Start Locally
```bash
# Terminal 1: FastAPI API & Durable Queue Worker
uvicorn backend.app.main:app --host 127.0.0.1 --port 8000 --reload

# Terminal 2: Next.js 16 Precision Observatory UI
cd apps/web && npm run dev
```
Open `http://localhost:3000`.

---

## Verification & Testing Commands

```bash
# Backend lint & static typecheck
ruff check backend
pyright backend/app

# Full backend unit, security, Whop billing, Postgres RLS & 9-engine Proving Ground suite
pytest -v backend/tests

# Full per-engine accuracy benchmark + 20-agent batched simulation eval
python -m backend.evals.run_benchmark

# Frontend typecheck, flat-config ESLint & production build
cd apps/web
npm run typecheck
npm run lint
npm run build

# Automated secret & git-history hygiene scan
python scripts/secret_scan.py
```

---

## Benchmark & Evaluation Results

Measured directly against CrowdLens's embedded Proving Ground (`backend/proving_ground/ground_truth_manifest.json` — 37 primary defects across WorkspaceSaaS, CommerceFlow, and BookingPortal, clean `defects=none` variant, and 10 held-out defects on `/heldout/clinic`). Full JSON artifact: `backend/evals/latest_benchmark_report.json`.

<!-- BENCHMARK_RESULTS_START -->
Measured on 2026-11-20 against embedded Proving Ground (`APP_ENV=test`, deterministic local mode without live `ANTHROPIC_API_KEY`; `live_payment_hard_refusal_passed: true`):

| Engine | Primary Recall | Primary Precision | Clean Variant Findings (`defects=none`) | Held-Out Recall (`/heldout/clinic`) |
| --- | ---: | ---: | ---: | ---: |
| **Accessibility** | 100.0% (6/6) | 100.0% | 70\* | 50.0% (1/2) |
| **Responsive** | 100.0% (4/4) | 41.7% | 28\* | 100.0% (1/1) |
| **Sandbox Payments** | 100.0% (4/4) | 100.0% | 0 | 0.0% (0/1) |
| **Authorized Load (k6)** | 100.0% (2/2) | 100.0% | 0 | N/A |
| **Security Hygiene** | 80.0% (4/5) | 100.0% | 3 | 100.0% (1/1) |
| **Cross-Browser (3 engines)** | 50.0% (1/2) | 100.0% | 0 | 0.0% (0/1) |
| **Usability / UX** | 40.0% (2/5) | 100.0% | 0 | 0.0% (0/1) |
| **Performance** | 33.3% (1/3) | 100.0% | 0 | 0.0% (0/1) |
| **Functional** | 16.7% (1/6) | 50.0% | 0 | 0.0% (0/2) |
| **Aggregate Primary** | **67.6% (25/37)** | — | **101** | **30.0% (3/10)** |

\*_Notes on clean variant & recall:_ Proving Ground's minimal `defects=none` HTML omits global landmarks/contrast styling that `axe-core` and touch-target heuristics genuinely flag as real HTML issues, while functional/UX defects requiring interactive multi-step form triggers (`FUNC-SHOP-01`, `FUNC-BOOK-01`, `UX-SHOP-01`, `UX-BOOK-01`) and held-out clinic interactions benefit from live LLM agent sessions once `ANTHROPIC_API_KEY` is configured.

### 20-Agent Batched Simulation Eval (`concurrency=2`, Local Windows 16 GB Host)
- **Completion & Reliability:** `20 / 20` agents completed, **`0` OOM/recycle crashes**, `25.41s` wall-clock.
- **Mechanical Constraint Enforcement:** `keyboard_only` (`3` sessions) -> **`0` pointer events**; `ax_tree_probe` (`1` session) -> **`0` pointer events**; low-patience (`4` sessions) averaged `3.50` steps vs high-patience (`16` sessions) `3.81` steps.
- **Memory & Variable Cost:** Total host system RAM peaked at `12.24 GB` (inclusive of Windows OS, IDE, and PostgreSQL 16; `BoundedBrowserPool` cleanly recycled Chromium between batches). Variable LLM cost was `$0.00` in deterministic local mode (live Claude Haiku 5.5 / Sonnet 5.5 runs enforce hard caps of `$4.50`/run and `$20.00` global).
<!-- BENCHMARK_RESULTS_END -->

---

## Commercial VPS Production Deployment

CrowdLens deploys cleanly to any commercial Linux VPS (Hetzner, DigitalOcean, Linode — 8–16 GB RAM) using `docker-compose.prod.yml` with Caddy automatic HTTPS and Cloudflare R2 object storage (zero Kubernetes, zero Temporal, zero Hobby-tier hosting restrictions):

```bash
cp .env.example .env
# Edit .env with production secrets, CROWDLENS_DOMAIN, STORAGE_BACKEND=r2, and Cloudflare R2 credentials
docker compose -f docker-compose.prod.yml up -d --build
docker compose -f docker-compose.prod.yml exec api alembic upgrade head
```

The `browser-worker` container runs non-root with `read_only: true`, `cap_drop: [ALL]`, `security_opt: [no-new-privileges:true]`, `pids_limit: 256`, and `mem_limit: 4g`.
