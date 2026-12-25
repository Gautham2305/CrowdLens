import React from "react";
import Link from "next/link";
import { notFound } from "next/navigation";
import { BrandMark } from "@/components/AppShell";

type Doc = { title: string; updated: string; sections: Array<{ h: string; p: string }> };

const UPDATED = "25 December 2026";

const LEGAL_DOCS: Record<string, Doc> = {
  terms: {
    title: "Terms of Service",
    updated: UPDATED,
    sections: [
      { h: "1. What you may test", p: "CrowdLens opens web applications with simulated visitors and automatic checks. Test only sites that you own, or sites whose owner has allowed the test in writing. You prove control of a domain before CrowdLens reads more than its first page. Changes to data and load tests need a further statement from the owner of your workspace." },
      { h: "2. What the results mean", p: "Each finding shows how sure it is: confirmed by an independent check, repeated, seen once, or advice. Simulated visitors are not people, so their results do not predict conversion. The accessibility checks do not certify conformance with WCAG or any law. No report proves that a site has no defects." },
      { h: "3. Credits and payment", p: "One credit lets one simulated visitor work in one run. Credits are reserved when a run starts. You pay only for visitors whose result your application decided, and the rest comes back. Credits that you have not used stay in your workspace while it exists. Whop handles payments and subscriptions." },
    ],
  },
  privacy: {
    title: "Privacy Policy",
    updated: UPDATED,
    sections: [
      { h: "1. Your account", p: "You sign in with Google. CrowdLens stores your name, email address and the identifier of your Google account. Your workspace is separated from every other workspace inside the database. If you link Whop, CrowdLens also stores the identifier of that account." },
      { h: "2. What a run collects", p: "A run stores page addresses, page text, the addresses and results of network requests, and measurements from the site that you test. If the owner of a workspace allows it, a run also stores small pictures of the elements that have a confirmed defect. Values typed into forms, email addresses, card numbers and access tokens are removed before storage where CrowdLens can recognise them. Names in ordinary page text are removed only when a form on the site has shown them. Text inside images is not recognised. For this reason, use test data." },
      { h: "3. Test accounts", p: "Passwords for test accounts are encrypted with a key of your own workspace. They are never shown again and never sent to a language model." },
      { h: "4. Language models", p: "Page text, addresses and, for difficult steps, a drawing of the page layout with small pieces of the page go to Anthropic, which provides the models behind the simulated visitors. The owner of a workspace can switch this off in the settings. New runs with simulated visitors are then not possible." },
      { h: "5. How long data stays", p: "The owner sets how long evidence is kept, between 7 and 365 days. After that, evidence and findings are deleted automatically. Backups are replaced within about five weeks, so deleted data can remain in them for that time." },
      { h: "6. Closing a workspace", p: "The owner can close a workspace in the settings. Its projects, evidence and accounts are erased. Payment records stay for the period that tax law requires, without your name." },
    ],
  },
  refunds: {
    title: "Refund Policy",
    updated: UPDATED,
    sections: [
      { h: "1. Ending a subscription", p: "You can cancel at any time under Billing and credits. The plan stays active until the end of the period that you paid for, and does not renew." },
      { h: "2. When you can ask for a refund", p: "You can ask for a refund of a first subscription or a credit pack within 7 days, if you have used less than 10% of its credits. Use the Whop Resolution Center or our support. The credits of a refunded purchase are removed from your workspace." },
    ],
  },
  aup: {
    title: "Acceptable Use Policy",
    updated: UPDATED,
    sections: [
      { h: "1. What is not allowed", p: "Do not use CrowdLens to scan or attack sites without permission, to try stolen passwords, to overload a service, to get past robot checks, or to test systems of third parties." },
      { h: "2. What CrowdLens refuses", p: "CrowdLens does not open private network addresses. It does not solve robot checks. It does not pay with real money: it stops at a checkout that is not in test mode. A load test needs a proved domain, a sandbox and a signed permission with a limit and an end time, and it can be stopped at any moment." },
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
