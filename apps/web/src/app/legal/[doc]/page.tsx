import React from "react";
import Link from "next/link";
import { notFound } from "next/navigation";
import { BrandMark } from "@/components/AppShell";

const LEGAL_DOCS: Record<string, { title: string; updated: string; sections: Array<{ h: string; p: string }> }> = {
  terms: {
    title: "Terms of Service",
    updated: "November 2026",
    sections: [
      {
        h: "1. Authorized Testing Only",
        p: "CrowdLens is an automated application quality, usability, accessibility, and authorized performance testing platform. You may only execute state-changing, authenticated, payment-sandbox, or load tests against domains you legally own or hold explicit written authorization to test.",
      },
      {
        h: "2. Evidence Provenance & Disclaimers",
        p: "CrowdLens clearly labels measured technical findings separately from synthetic behavioral persona observations. Synthetic agents are mechanically constrained behavioral probes and do not constitute human conversion guarantees or certified WCAG legal compliance audits.",
      },
      {
        h: "3. Billing, Credits & Subscriptions",
        p: "Commercial subscriptions and credit packs are processed via Whop. Unused monthly credits follow your active plan cycle; reserved credits for cancelled or partially failed runs are automatically refunded to your workspace ledger.",
      },
    ],
  },
  privacy: {
    title: "Privacy Policy",
    updated: "November 2026",
    sections: [
      {
        h: "1. Account & Workspace Isolation",
        p: "CrowdLens authenticates users via Google OAuth 2.0 and isolates every workspace's projects, artifacts, and caches using PostgreSQL Row-Level Security. Credentials stored for authenticated staging tests are encrypted at rest with per-organization AES-256-GCM keys and redacted across screenshots, HAR logs, traces, and LLM payloads.",
      },
      {
        h: "2. Data Retention & Deletion",
        p: "Workspace owners may configure artifact retention windows (7 to 365 days) and may permanently delete their account and all associated workspace data at any time from Workspace Settings.",
      },
    ],
  },
  refunds: {
    title: "Refund Policy",
    updated: "November 2026",
    sections: [
      {
        h: "1. Subscription Cancellations",
        p: "You may cancel recurring subscriptions at any time from Billing & Credits. Access continues until the end of your current paid billing period with zero automatic renewal.",
      },
      {
        h: "2. Refund Eligibility",
        p: "First-time subscriptions or unused credit packs may be refunded within 7 days of purchase via Whop Resolution Center or support if fewer than 10% of allocated credits have been consumed. Refunded credits and entitlements are revoked automatically upon refund processing.",
      },
    ],
  },
  aup: {
    title: "Acceptable Use Policy (Authorized Testing)",
    updated: "November 2026",
    sections: [
      {
        h: "1. Prohibited Misuse",
        p: "CrowdLens must never be used for unauthorized scanning, exploitation, credential stuffing, denial-of-service attacks, CAPTCHA circumvention, or probing third-party infrastructure without domain ownership verification.",
      },
      {
        h: "2. Mandatory Technical Guardrails",
        p: "CrowdLens enforces network-level SSRF & DNS-rebinding prevention, hard-blocks live payment card input, requires DNS/file/meta domain verification plus signed time-windowed authorization for load tests, and maintains an immediate emergency kill switch.",
      },
    ],
  },
};

export default async function LegalPage({ params }: { params: Promise<{ doc: string }> }) {
  const { doc } = await params;
  const content = LEGAL_DOCS[doc];
  if (!content) notFound();

  return (
    <div className="min-h-screen bg-[var(--bg-canvas)] text-[var(--text-primary)]">
      <header className="border-b border-[var(--border-subtle)] bg-[var(--bg-surface)]">
        <div className="mx-auto flex h-14 max-w-4xl items-center justify-between px-4 sm:px-6">
          <Link href="/" className="no-underline">
            <BrandMark />
          </Link>
          <Link href="/" className="text-xs text-[var(--text-secondary)] hover:text-[var(--text-primary)]">
            Back to home
          </Link>
        </div>
      </header>
      <main className="mx-auto max-w-4xl px-4 py-12 sm:px-6">
        <h1 className="text-3xl font-semibold">{content.title}</h1>
        <p className="mt-2 font-mono text-xs text-[var(--text-muted)]">Last updated: {content.updated}</p>
        <div className="mt-8 space-y-6">
          {content.sections.map((s) => (
            <section key={s.h} className="obs-panel p-5">
              <h2 className="text-base font-semibold">{s.h}</h2>
              <p className="mt-2 text-sm leading-relaxed text-[var(--text-secondary)]">{s.p}</p>
            </section>
          ))}
        </div>
      </main>
    </div>
  );
}
