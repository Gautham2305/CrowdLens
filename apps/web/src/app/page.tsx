"use client";

import React, { useEffect, useState } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import {
  Activity,
  CheckCircle2,
  Cpu,
  Eye,
  Gauge,
  Globe,
  KeyRound,
  Layers,
  Moon,
  ShieldCheck,
  Sun,
  Zap,
} from "lucide-react";
import { BrandMark } from "@/components/AppShell";
import { ProvenanceBadge } from "@/components/ProvenanceBadge";
import { useTheme } from "@/components/ThemeProvider";
import { apiFetch } from "@/lib/api";

interface BillingPlanInfo {
  name: string;
  price_usd: number;
  credits: number;
  billing_period?: string;
  max_agents?: number;
}

const NINE_ENGINES = [
  { name: "Functional reliability", icon: Cpu, detail: "Uncaught JS errors, HTTP 4xx/5xx, dead clicks, broken assets, form boundary probes." },
  { name: "Usability & UX friction", icon: Eye, detail: "Path efficiency vs discovered AppModel, backtracks, patience abandonment, grounded heuristics." },
  { name: "Accessibility & keyboard", icon: KeyRound, detail: "axe-core on every visited state, deterministic Tab walker, focus-trap & AX-tree perception probe." },
  { name: "Responsive layout", icon: Layers, detail: "390px mobile, 768px tablet & 1440px desktop overflow, touch-target & elementFromPoint occlusion." },
  { name: "Cross-browser differential", icon: Globe, detail: "Chromium, Firefox & WebKit engine comparisons on critical states and flows." },
  { name: "Performance diagnostics", icon: Gauge, detail: "Real-interaction Web Vitals (LCP, CLS, INP), Lighthouse lab audits & CrUX real-user field data." },
  { name: "Sandbox payments & billing", icon: CheckCircle2, detail: "Strict test-mode guard, price consistency, decline recovery & cancellation-friction ratio." },
  { name: "Authorized load & capacity", icon: Zap, detail: "HAR-to-k6 compiler, signed load authorization, concurrent browser UX probe & kill switch." },
  { name: "Passive security hygiene", icon: ShieldCheck, detail: "CSP/HSTS/XFO headers, cookie flags, exposed source maps, URL leaks & prompt-injection detection." },
];

export default function LandingPage() {
  const router = useRouter();
  const { theme, toggleTheme } = useTheme();
  const [auditUrl, setAuditUrl] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [plans, setPlans] = useState<Record<string, BillingPlanInfo>>({});

  useEffect(() => {
    apiFetch<{ plans: Record<string, BillingPlanInfo> }>("/api/billing/plans")
      .then((d) => setPlans(d.plans || {}))
      .catch(() => {});
  }, []);

  const handleInstantAudit = async (e: React.FormEvent) => {
    e.preventDefault();
    setError(null);
    const cleaned = auditUrl.trim();
    if (!cleaned) return;
    const normalized = /^https?:\/\//i.test(cleaned) ? cleaned : `https://${cleaned}`;
    setSubmitting(true);
    try {
      const res = await apiFetch<{ run_id: string }>("/api/runs/instant-audit", {
        method: "POST",
        body: JSON.stringify({ url: normalized }),
      });
      router.push(`/audit/${res.run_id}`);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not start Instant Audit.");
    } finally {
      setSubmitting(false);
    }
  };

  const displayPlans = Object.entries(plans).filter(([slug]) =>
    ["builder", "pro_team", "agency_scale"].includes(slug)
  );

  return (
    <div className="min-h-screen bg-[var(--bg-canvas)] text-[var(--text-primary)]">
      {/* Minimal Structural Navigation */}
      <header className="border-b border-[var(--border-subtle)] bg-[var(--bg-surface)]">
        <div className="mx-auto flex h-14 max-w-6xl items-center justify-between px-4 sm:px-6">
          <Link href="/" className="no-underline">
            <BrandMark />
          </Link>
          <nav className="hidden items-center gap-6 text-sm text-[var(--text-secondary)] sm:flex">
            <a href="#engines" className="hover:text-[var(--text-primary)]">Engines</a>
            <a href="#methodology" className="hover:text-[var(--text-primary)]">Evidence tiers</a>
            <a href="#pricing" className="hover:text-[var(--text-primary)]">Pricing</a>
          </nav>
          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={toggleTheme}
              aria-label={`Switch to ${theme === "dark" ? "light" : "dark"} theme`}
              className="inline-flex h-8 w-8 items-center justify-center rounded border border-[var(--border-subtle)] text-[var(--text-secondary)] hover:bg-[var(--bg-elevated)]"
            >
              {theme === "dark" ? <Sun className="h-4 w-4" /> : <Moon className="h-4 w-4" />}
            </button>
            <Link
              href="/login"
              className="whitespace-nowrap rounded border border-[var(--border-subtle)] px-2.5 py-1 text-xs text-[var(--text-primary)] hover:bg-[var(--bg-elevated)] sm:px-3 sm:py-1.5 sm:text-sm"
            >
              Sign in
            </Link>
            <Link
              href="/dashboard"
              className="whitespace-nowrap rounded bg-[var(--accent)] px-2.5 py-1 text-xs font-medium text-[var(--accent-foreground)] hover:bg-[var(--accent-hover)] sm:px-3 sm:py-1.5 sm:text-sm"
            >
              <span className="sm:hidden">Observatory</span>
              <span className="hidden sm:inline">Open observatory</span>
            </Link>
          </div>
        </div>
      </header>

      {/* Hero — Optical Telemetry Bench */}
      <section className="border-b border-[var(--border-subtle)]">
        <div className="mx-auto grid max-w-6xl gap-10 px-4 py-16 sm:px-6 lg:grid-cols-12 lg:py-20">
          <div className="lg:col-span-7">
            <h1 className="max-w-2xl text-3xl font-semibold leading-tight text-[var(--text-primary)] sm:text-4xl lg:text-5xl">
              Find out who gets stuck in your application, and prove why it broke.
            </h1>
            <p className="mt-5 max-w-xl text-base leading-relaxed text-[var(--text-secondary)]">
              Enter any web application URL. CrowdLens maps its workflows, generates up to 20
              application-specific personas with mechanically enforced browser constraints, and runs
              nine deterministic testing engines—backed by screenshots, traces, and verifiable
              reproduction scripts.
            </p>

            {/* Working Public Instant Audit Launcher */}
            <form onSubmit={handleInstantAudit} className="mt-8 max-w-xl">
              <label htmlFor="instant-audit-url" className="block text-sm font-medium text-[var(--text-primary)]">
                Run a read-only Instant Audit
              </label>
              <div className="mt-2 flex flex-col gap-2 sm:flex-row">
                <input
                  id="instant-audit-url"
                  type="url"
                  required
                  value={auditUrl}
                  onChange={(e) => setAuditUrl(e.target.value)}
                  placeholder="https://your-app.com"
                  className="flex-1 rounded border border-[var(--border-strong)] bg-[var(--bg-surface)] px-3.5 py-2.5 font-mono text-sm text-[var(--text-primary)] placeholder:text-[var(--text-muted)]"
                />
                <button
                  type="submit"
                  disabled={submitting}
                  className="rounded bg-[var(--accent)] px-5 py-2.5 text-sm font-medium text-[var(--accent-foreground)] hover:bg-[var(--accent-hover)] disabled:opacity-60"
                >
                  {submitting ? "Starting audit..." : "Run Instant Audit"}
                </button>
              </div>
              <p className="mt-2 text-xs text-[var(--text-muted)]">
                Observe mode only (zero form submissions or mutations). Runs deterministic engines plus two adaptive personas.
              </p>
              {error && (
                <p role="alert" className="mt-2 text-xs font-medium text-[var(--prov-reproduced)]">
                  {error}
                </p>
              )}
            </form>
          </div>

          {/* Right Specimen: Evidence Provenance Architecture */}
          <div className="obs-panel flex flex-col justify-between p-5 lg:col-span-5">
            <div>
              <div className="flex items-center justify-between border-b border-[var(--border-subtle)] pb-3">
                <span className="text-sm font-medium text-[var(--text-primary)]">
                  Evidence provenance discipline
                </span>
                <Activity className="h-4 w-4 text-[var(--accent)]" />
              </div>
              <p className="mt-3 text-xs leading-relaxed text-[var(--text-secondary)]">
                Every finding published by CrowdLens carries at least one SHA-256 content-addressed
                artifact and an explicit provenance tier separating deterministic measurements from
                synthetic behavioral probes.
              </p>
              <div className="mt-4 space-y-2.5 text-xs">
                <div className="flex items-center justify-between gap-2 border-b border-[var(--border-subtle)] pb-2">
                  <ProvenanceBadge provenance="measured" />
                  <span className="text-right text-[var(--text-secondary)]">axe-core, Web Vitals, HTTP &amp; DOM geometry</span>
                </div>
                <div className="flex items-center justify-between gap-2 border-b border-[var(--border-subtle)] pb-2">
                  <ProvenanceBadge provenance="reproduced" />
                  <span className="text-right text-[var(--text-secondary)]">3x zero-LLM replay + .spec.ts export</span>
                </div>
                <div className="flex items-center justify-between gap-2 border-b border-[var(--border-subtle)] pb-2">
                  <ProvenanceBadge provenance="observed" />
                  <span className="text-right text-[var(--text-secondary)]">Captured with evidence; intermittent rate</span>
                </div>
                <div className="flex items-center justify-between gap-2 border-b border-[var(--border-subtle)] pb-2">
                  <ProvenanceBadge provenance="synthetic_behavioral" />
                  <span className="text-right text-[var(--text-secondary)]">Mechanically constrained persona probes</span>
                </div>
                <div className="flex items-center justify-between gap-2">
                  <ProvenanceBadge provenance="human_validated" />
                  <span className="text-right text-[var(--text-secondary)]">Chrome UX Report &amp; volunteer companion tasks</span>
                </div>
              </div>
            </div>
            <div className="mt-5 rounded bg-[var(--bg-elevated)] p-3 font-mono text-[11px] text-[var(--text-secondary)]">
              Safety policy: live payment keys (pk_live_) hard-blocked; CAPTCHAs reported, never bypassed; load tests require signed domain authorization.
            </div>
          </div>
        </div>
      </section>

      {/* Nine Integrated Engines */}
      <section id="engines" className="border-b border-[var(--border-subtle)] py-14">
        <div className="mx-auto max-w-6xl px-4 sm:px-6">
          <h2 className="text-2xl font-semibold text-[var(--text-primary)]">
            Nine integrated testing engines
          </h2>
          <p className="mt-2 max-w-2xl text-sm text-[var(--text-secondary)]">
            Deterministic instrumentation handles technical diagnostics without wasting LLM tokens,
            while up to 20 mechanically enforced personas probe real workflows. Every inapplicable or
            blocked engine is explicitly accounted for in the Coverage Map.
          </p>
          <div className="mt-8 grid gap-px overflow-hidden rounded-md border border-[var(--border-subtle)] bg-[var(--border-subtle)] sm:grid-cols-2 lg:grid-cols-3">
            {NINE_ENGINES.map((eng) => {
              const Icon = eng.icon;
              return (
                <div key={eng.name} className="bg-[var(--bg-surface)] p-5">
                  <div className="flex items-center gap-2.5">
                    <Icon className="h-4 w-4 text-[var(--accent)]" />
                    <h3 className="text-sm font-semibold text-[var(--text-primary)]">{eng.name}</h3>
                  </div>
                  <p className="mt-2 text-xs leading-relaxed text-[var(--text-secondary)]">
                    {eng.detail}
                  </p>
                </div>
              );
            })}
          </div>
        </div>
      </section>

      {/* Methodology Honesty */}
      <section id="methodology" className="border-b border-[var(--border-subtle)] py-14">
        <div className="mx-auto max-w-6xl px-4 sm:px-6">
          <h2 className="text-2xl font-semibold text-[var(--text-primary)]">
            Mechanically enforced constraints, never prompt theater
          </h2>
          <div className="mt-6 grid gap-6 md:grid-cols-3">
            <div className="obs-panel p-5">
              <h3 className="text-sm font-semibold">Real browser constraints</h3>
              <p className="mt-2 text-xs leading-relaxed text-[var(--text-secondary)]">
                Keyboard-only personas have pointer actions removed from their tool schema.
                Accessibility-Tree-Only Perception Probes receive zero screenshots—only the linearized
                browser AX tree—exposing unlabeled controls honestly while clearly stating they do not
                replace real NVDA/VoiceOver human testing.
              </p>
            </div>
            <div className="obs-panel p-5">
              <h3 className="text-sm font-semibold">Independent completion verification</h3>
              <p className="mt-2 text-xs leading-relaxed text-[var(--text-secondary)]">
                Agents never grade their own homework. Task success is verified against DOM, URL,
                and HTTP postconditions, and reproducible functional defects are replayed 3x in fresh
                browser contexts with zero LLM calls.
              </p>
            </div>
            <div className="obs-panel p-5">
              <h3 className="text-sm font-semibold">Owned Playwright &amp; k6 outputs</h3>
              <p className="mt-2 text-xs leading-relaxed text-[var(--text-secondary)]">
                Export verified bug reproductions as standalone Playwright TypeScript tests,
                authorized load recordings as correlated k6 scripts, plus SARIF, JUnit XML, CSV, JSON,
                and print-engineered PDF reports.
              </p>
            </div>
          </div>
        </div>
      </section>

      {/* Transparent Whop-Powered Pricing */}
      <section id="pricing" className="py-14">
        <div className="mx-auto max-w-6xl px-4 sm:px-6">
          <h2 className="text-2xl font-semibold text-[var(--text-primary)]">
            Transparent credit-based pricing
          </h2>
          <p className="mt-2 text-sm text-[var(--text-secondary)]">
            1 credit equals 1 autonomous agent session (20 credits for a complete 20-agent
            simulation with all applicable engines). Commercial checkout and subscriptions are
            processed via Whop.
          </p>
          <div className="mt-8 grid gap-5 md:grid-cols-3">
            {(displayPlans.length > 0
              ? displayPlans
              : ([
                  ["builder", { name: "Builder", price_usd: 49, credits: 120, billing_period: "monthly" }],
                  ["pro_team", { name: "Pro Team", price_usd: 149, credits: 400, billing_period: "monthly" }],
                  ["agency_scale", { name: "Agency & Scale", price_usd: 349, credits: 1000, billing_period: "monthly" }],
                ] as Array<[string, BillingPlanInfo]>)
            ).map(([slug, plan]) => (
              <div key={slug} className="obs-panel flex flex-col justify-between p-6">
                <div>
                  <h3 className="text-base font-semibold text-[var(--text-primary)]">{plan.name}</h3>
                  <div className="mt-3 flex items-baseline gap-1">
                    <span className="font-mono text-3xl font-semibold">${plan.price_usd}</span>
                    <span className="text-xs text-[var(--text-secondary)]">/ month</span>
                  </div>
                  <p className="mt-2 font-mono text-xs text-[var(--accent-text)]">
                    {plan.credits} credits / month ({Math.floor(plan.credits / 20)} full 20-agent runs)
                  </p>
                </div>
                <Link
                  href="/settings/billing"
                  className="mt-6 block rounded border border-[var(--border-strong)] bg-[var(--bg-elevated)] px-4 py-2 text-center text-sm font-medium text-[var(--text-primary)] hover:border-[var(--accent)]"
                >
                  Choose {plan.name}
                </Link>
              </div>
            ))}
          </div>
        </div>
      </section>

      <footer className="border-t border-[var(--border-subtle)] bg-[var(--bg-surface)] py-8 text-xs text-[var(--text-secondary)]">
        <div className="mx-auto flex max-w-6xl flex-col items-start justify-between gap-4 px-4 sm:flex-row sm:items-center sm:px-6">
          <BrandMark />
          <div className="flex flex-wrap gap-5">
            <Link href="/legal/terms" className="hover:text-[var(--text-primary)]">Terms of Service</Link>
            <Link href="/legal/privacy" className="hover:text-[var(--text-primary)]">Privacy Policy</Link>
            <Link href="/legal/refunds" className="hover:text-[var(--text-primary)]">Refund Policy</Link>
            <Link href="/legal/aup" className="hover:text-[var(--text-primary)]">Acceptable Use Policy</Link>
          </div>
        </div>
      </footer>
    </div>
  );
}
