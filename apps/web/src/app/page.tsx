"use client";

import React from "react";
import { type Lane, CrowdBoard } from "@/components/CrowdBoard";
import { DispositionBadge, dispositionAbout } from "@/components/ProvenanceBadge";
import { PublicFrame } from "@/components/PublicFrame";
import { ButtonLink, Ready } from "@/components/ui";
import { plural } from "@/lib/format";
import { useResource } from "@/lib/hooks";
import type { Plan } from "@/lib/plans";
import { ABOUT_ENGINE, ENGINES } from "@/lib/runs";

const EXAMPLE: Lane[] = [
  { id: "a", who: "Phone, scans quickly", steps: 6, state: "reached", result: "Started the subscription" },
  { id: "b", who: "Keyboard only", steps: 9, state: "stopped", result: "The Tab key cannot leave the card form" },
  { id: "c", who: "Screen reader view", steps: 4, state: "stopped", result: "The plan button has no name" },
  { id: "d", who: "Reads everything, 200% zoom", steps: 14, state: "reached", result: "Started the subscription" },
  { id: "e", who: "Tablet, watches the price", steps: 7, state: "stopped", result: "$29 became $49 at checkout" },
  { id: "f", who: "Expert, looks for shortcuts", steps: 5, state: "reached", result: "Started the subscription" },
];

const TEST = `test('"Pro" has different prices', async ({ page }) => {
  const pages = [["/pricing", "29"], ["/checkout", "49"]];
  const stated = [];
  for (const [url, amount] of pages) {
    await page.goto(url);
    const text = await page.locator('body').innerText();
    stated.push(text.includes(amount) ? amount : 'changed');
  }
  const prices = stated.filter(value => value !== 'changed');
  expect(new Set(prices).size).toBeLessThanOrEqual(1);
});`;

const LIMITS = [
  ["It reads until you prove that the site is yours.", "You then choose which parts may be read, and what may be tested."],
  ["It never submits a form on a live site.", "Forms, checkouts and test accounts are used only on a copy that you mark as a sandbox."],
  ["Load tests need your permission first.", "You set how many visitors, and until when. You can withdraw the permission and stop a test while it runs."],
  ["Whole-page pictures are never kept.", "Small pictures of a faulty element are off until you allow them, and text fields in them are covered."],
];

function PriceList({ title, plans }: { title: string; plans: Plan[] }) {
  return (
    <div>
      <h3 className="border-b-2 border-[var(--text-primary)] pb-3 text-lg font-bold">{title}</h3>
      <ul>
        {plans.map((plan) => (
          <li key={plan.name} className="flex items-baseline justify-between gap-4 border-b border-[var(--border-subtle)] py-4">
            <span><span className="text-lg font-bold">{plan.name}</span><span className="block text-[var(--text-secondary)]">{plural(plan.credits, "credit")}{plan.allow_schedules ? ", and runs on a schedule" : ""}</span></span>
            <span className="text-3xl font-bold tabular-nums">${plan.price_usd}</span>
          </li>
        ))}
      </ul>
    </div>
  );
}

export default function LandingPage() {
  const plans = useResource<{ plans: Record<string, Plan> }>("/api/billing/plans");
  return (
    <PublicFrame sign nav={<>
      <a className="btn btn-quiet hidden sm:inline-flex" href="#checks">Checks</a>
      <a className="btn btn-quiet hidden sm:inline-flex" href="#pricing">Pricing</a>
      <ButtonLink variant="quiet" href="/dashboard">Sign in</ButtonLink>
    </>}>
      <main>
        <div className="sign">
          <div className="mx-auto max-w-6xl px-4 pb-14 pt-10 sm:px-6 sm:pt-16">
            <div className="grid items-end gap-x-12 gap-y-6 lg:grid-cols-[minmax(0,7fr)_minmax(0,5fr)]">
              <h1 className="text-[clamp(2.5rem,6.5vw,4.75rem)] font-bold leading-[1.02]">See where visitors stop, and why</h1>
              <div>
                <p className="text-lg text-[var(--text-secondary)]">
                  CrowdLens sends up to 20 simulated visitors through your web application. Each one has a goal, a device and its own way of reading.
                </p>
                <ButtonLink variant="primary" className="mt-6" href="/onboarding">Test your application</ButtonLink>
              </div>
            </div>
            <figure className="mt-12 sm:mt-16">
              <CrowdBoard play lanes={EXAMPLE} label="Example of six visitors" />
              <figcaption className="hint mt-4">An example with invented visitors who try to start a subscription. One piece of line is one step.</figcaption>
            </figure>
          </div>
        </div>

        <div className="mx-auto max-w-6xl space-y-24 px-4 py-20 sm:px-6">
          <section className="grid gap-x-12 gap-y-8 lg:grid-cols-[minmax(0,5fr)_minmax(0,7fr)]">
            <div>
              <h2 className="text-3xl font-bold">From a stop to a fix that stays</h2>
              <p className="mt-4 text-[var(--text-secondary)]">
                Each defect comes with the page, the element, the reason for its rating and a way to fix it. When a second check confirms it, you
                also get a Playwright test. The test fails today and passes once the defect is gone.
              </p>
              <p className="mt-4 text-[var(--text-secondary)]">You can also take the results as a PDF, or as JSON, CSV, SARIF and JUnit files for your own tools.</p>
            </div>
            <figure className="panel min-w-0">
              <DispositionBadge value="confirmed_defect" />
              <h3 className="mt-3 text-lg font-bold">“Pro” has different prices on different pages</h3>
              <p className="mt-1 text-[var(--text-secondary)]">The price is $29 on /pricing and $49 on /checkout.</p>
              <pre tabIndex={0} aria-label="Example of an exported test" className="mt-5 overflow-x-auto rounded-[3px] bg-[var(--bg-canvas)] p-4 text-xs leading-relaxed">{TEST}</pre>
              <figcaption className="hint mt-3">The test is shortened here. The shop is an example.</figcaption>
            </figure>
          </section>

          <section>
            <h2 className="max-w-2xl text-3xl font-bold">It tells you how sure it is</h2>
            <p className="mt-4 max-w-2xl text-[var(--text-secondary)]">
              Automatic reviews often present a guess as a fact. Every finding here says what was seen, and by how many checks.
            </p>
            <dl className="mt-8 grid gap-x-12 gap-y-8 md:grid-cols-2">
              {["confirmed_defect", "unconfirmed_candidate", "qualitative_observation", "testing_limitation"].map((key) => (
                <div key={key}><dt><DispositionBadge value={key} /></dt><dd className="mt-2">{dispositionAbout(key)}</dd></div>
              ))}
            </dl>
          </section>

          <section id="checks" className="scroll-mt-8">
            <h2 className="text-3xl font-bold">Nine checks run beside the visitors</h2>
            <dl className="mt-8 border-t-2 border-[var(--text-primary)]">
              {Object.entries(ENGINES).map(([key, name]) => (
                <div key={key} className="grid items-baseline gap-x-12 gap-y-1 border-b border-[var(--border-subtle)] py-4 sm:grid-cols-[minmax(0,4fr)_minmax(0,8fr)]">
                  <dt className="text-lg font-bold">{name}</dt><dd className="text-[var(--text-secondary)]">{ABOUT_ENGINE[key]}.</dd>
                </div>
              ))}
            </dl>
          </section>

          <section>
            <h2 className="text-3xl font-bold">It stays inside your limits</h2>
            <ul className="mt-8 grid gap-x-12 gap-y-8 md:grid-cols-2">
              {LIMITS.map(([rule, detail]) => <li key={rule}><p className="text-lg font-bold">{rule}</p><p className="mt-1 text-[var(--text-secondary)]">{detail}</p></li>)}
            </ul>
          </section>

          <section id="pricing" className="scroll-mt-8">
            <h2 className="text-3xl font-bold">One credit pays for one visitor</h2>
            <p className="mt-4 max-w-2xl text-[var(--text-secondary)]">
              You pay only for visitors that your application answered. If a run fails on our side, all its credits come back. Whop handles the payment.
            </p>
            <div className="mt-8">
              <Ready of={plans} rows={2}>
                {({ plans: offers }) => (
                  <div className="grid gap-x-12 gap-y-10 lg:grid-cols-[minmax(0,3fr)_minmax(0,2fr)]">
                    <PriceList title="Every month" plans={Object.values(offers).filter((plan) => plan.price_usd > 0 && plan.billing_period !== "one_time")} />
                    <PriceList title="Once, when you need more" plans={Object.values(offers).filter((plan) => plan.price_usd > 0 && plan.billing_period === "one_time")} />
                  </div>
                )}
              </Ready>
              <ButtonLink variant="primary" className="mt-6" href="/settings/billing">Choose a plan</ButtonLink>
            </div>
          </section>

          <section className="max-w-2xl">
            <h2 className="text-3xl font-bold">What it cannot tell you</h2>
            <p className="mt-4 text-[var(--text-secondary)]">
              The visitors are simulated. They find obstacles, but they do not predict how many real people will buy. No test finds every defect, so each
              report also lists what was not checked. When you need real people, you can send them a task from the report.
            </p>
          </section>
        </div>
      </main>
    </PublicFrame>
  );
}
