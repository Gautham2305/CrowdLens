"use client";

import React, { useEffect, useState } from "react";
import { useSearchParams } from "next/navigation";
import { CreditCard, ExternalLink, Link2 } from "lucide-react";
import { AppShell } from "@/components/AppShell";
import { apiFetch } from "@/lib/api";

interface BillingPlan {
  slug?: string;
  name: string;
  price_usd: number;
  credits: number;
  billing_period?: string;
  interval?: string;
  description?: string;
}

interface BillingSummary {
  provider: string;
  whop_env: string;
  whop_configured: boolean;
  plan_slug: string;
  entitlements?: { max_agents: number; schedules: boolean };
  credit_balance: number;
  dispute_hold: boolean;
  spendable_credits: number;
  credit_debt: number;
  reserved_credits: number;
  linked_whop_accounts: Array<{
    whop_user_id: string;
    whop_username: string | null;
    whop_email: string | null;
  }>;
  subscriptions: Array<{
    id: string;
    external_membership_id: string;
    plan_slug: string;
    status: string;
    cancel_at_period_end: boolean;
    created_at: string;
  }>;
  ledger: Array<{
    id: string;
    entry_type: string;
    delta: number;
    balance_after: number;
    description: string;
    created_at: string;
  }>;
}

export default function BillingSettingsPage() {
  const [plans, setPlans] = useState<Record<string, BillingPlan>>({});
  const [summary, setSummary] = useState<BillingSummary | null>(null);
  const [busyPlan, setBusyPlan] = useState<string | null>(null);
  const returned = useSearchParams().get("checkout") === "returned";
  const [message, setMessage] = useState<string | null>(returned
    ? "Checkout returned. Check the credit ledger for a settled grant. A redirect alone cannot confirm payment." : null);
  const [error, setError] = useState<string | null>(null);

  const loadData = async () => {
    const [pRes, sRes] = await Promise.all([
      apiFetch<{ plans: Record<string, BillingPlan> }>("/api/billing/plans"),
      apiFetch<BillingSummary>("/api/billing/summary"),
    ]);
    setPlans(pRes.plans || {});
    setSummary(sRes);
  };

  useEffect(() => {
    let active = true;
    Promise.all([
      apiFetch<{ plans: Record<string, BillingPlan> }>("/api/billing/plans"),
      apiFetch<BillingSummary>("/api/billing/summary"),
    ])
      .then(([pRes, sRes]) => {
        if (!active) return;
        setPlans(pRes.plans || {});
        setSummary(sRes);
      })
      .catch((e: Error) => {
        if (active) setError(e.message);
      });
    return () => {
      active = false;
    };
  }, []);

  const startCheckout = async (planSlug: string) => {
    setBusyPlan(planSlug);
    setError(null);
    setMessage(null);
    try {
      const res = await apiFetch<{ checkout_url: string; sandbox: boolean }>("/api/billing/checkout", {
        method: "POST",
        body: JSON.stringify({ plan_slug: planSlug, return_path: "/settings/billing?checkout=returned" }),
      });
      if (res.checkout_url) {
        window.location.assign(res.checkout_url);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to initialize Whop checkout.");
    } finally {
      setBusyPlan(null);
    }
  };

  const connectWhopAccount = async () => {
    setError(null);
    try {
      const res = await apiFetch<{ authorize_url: string }>("/api/auth/whop/connect", {
        method: "POST",
      });
      window.location.assign(res.authorize_url);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Whop OAuth connection is not configured yet.");
    }
  };

  const cancelSub = async (subId: string) => {
    setError(null);
    try {
      await apiFetch(`/api/billing/cancel/${subId}`, { method: "POST" });
      setMessage("Subscription scheduled to cancel at period end via Whop.");
      await loadData();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to cancel subscription.");
    }
  };

  return (
    <AppShell title="Commercial billing & credit ledger">
      {error && (
        <div className="mb-4 rounded border border-rose-500/40 bg-rose-500/10 p-3 text-sm text-rose-300">
          {error}
        </div>
      )}
      {message && (
        <div className="mb-4 rounded border border-emerald-500/40 bg-emerald-500/10 p-3 text-sm text-emerald-300">
          {message}
        </div>
      )}

      {/* Balance & Whop Link Overview */}
      <div className="mb-6 grid gap-4 md:grid-cols-3">
        <div className="rounded border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-4">
          <div className="text-xs text-[var(--text-secondary)]">Available simulation credits</div>
          <div className="mt-1 font-mono text-2xl font-semibold text-[var(--text-primary)]">
            {summary?.spendable_credits ?? "—"}
            {summary?.dispute_hold && <p role="status">Credits are on hold during payment dispute review. Ledger balance {summary.credit_balance}.</p>}
            {!!summary?.credit_debt && <p>Outstanding credits owed {summary.credit_debt}</p>}
          </div>
          <div className="mt-1 font-mono text-xs text-[var(--text-muted)]">
            {summary?.reserved_credits ?? 0} reserved for active runs
          </div>
        </div>

        <div className="rounded border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-4">
          <div className="text-xs text-[var(--text-secondary)]">Payment provider & plan</div>
          <div className="mt-1 text-base font-semibold capitalize text-[var(--text-primary)]">
            {(summary?.plan_slug || "starter").replace(/_/g, " ")} · Whop ({summary?.whop_env || "sandbox"})
          </div>
          {summary?.entitlements && (
            <div className="mt-1 text-xs text-[var(--text-muted)]">
              Up to {summary.entitlements.max_agents} personas per run · Scheduled runs {summary.entitlements.schedules ? "enabled" : "unavailable"}
            </div>
          )}
          <div className="mt-1 text-xs text-[var(--text-muted)]">
            {summary?.whop_configured
              ? "Checkout available. Credits appear after settlement."
              : "Checkout unavailable."}
          </div>
        </div>

        <div className="flex flex-col justify-between rounded border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-4">
          <div>
            <div className="text-xs text-[var(--text-secondary)]">Whop marketplace link</div>
            <div className="mt-1 text-xs text-[var(--text-primary)]">
              {summary?.linked_whop_accounts && summary.linked_whop_accounts.length > 0
                ? `Linked: ${summary.linked_whop_accounts[0].whop_username || summary.linked_whop_accounts[0].whop_user_id}`
                : "Not linked to a Whop membership profile"}
            </div>
          </div>
          <button
            type="button"
            onClick={connectWhopAccount}
            className="mt-3 inline-flex items-center justify-center gap-1.5 rounded border border-[var(--border-subtle)] bg-[var(--bg-canvas)] px-3 py-1.5 text-xs font-medium text-[var(--text-primary)] hover:border-[var(--border-strong)]"
          >
            <Link2 className="h-3.5 w-3.5" />
            Link Whop account
          </button>
        </div>
      </div>

      {/* Plans & One-Time Credit Packs */}
      <section className="mb-6">
        <h2 className="mb-3 text-sm font-semibold text-[var(--text-primary)]">
          Whop subscriptions & one-time credit packs
        </h2>
        <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
          {Object.entries(plans)
            .filter(([slug, plan]) => slug !== "instant_audit" && plan.price_usd > 0)
            .map(([slug, plan]) => (
            <div
              key={slug}
              className="flex flex-col justify-between rounded border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-4"
            >
              <div>
                <div className="flex items-center justify-between">
                  <h3 className="text-sm font-semibold text-[var(--text-primary)]">{plan.name}</h3>
                  <span className="rounded bg-[var(--bg-elevated)] px-2 py-0.5 font-mono text-[10px] text-[var(--text-secondary)]">
                    {(plan.billing_period || plan.interval || "plan").replace("_", " ")}
                  </span>
                </div>
                <div className="mt-2 font-mono text-2xl font-semibold text-[var(--text-primary)]">
                  ${plan.price_usd}
                </div>
                <div className="mt-1 font-mono text-xs text-[var(--accent-text)]">
                  {plan.credits} agent-run credits
                </div>
              </div>
              <button
                type="button"
                disabled={!!busyPlan || !summary?.whop_configured}
                onClick={() => startCheckout(slug)}
                className="mt-4 inline-flex w-full items-center justify-center gap-1.5 rounded bg-[var(--accent)] px-3 py-2 text-xs font-medium text-[var(--accent-foreground)] hover:opacity-95 disabled:opacity-60"
              >
                <CreditCard className="h-3.5 w-3.5" />
                {busyPlan === slug ? "Opening Whop..." : "Checkout with Whop"}
                <ExternalLink className="h-3 w-3" />
              </button>
            </div>
          ))}
        </div>
      </section>

      {/* Active Subscriptions */}
      <section className="mb-6 rounded border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-4">
        <h2 className="mb-3 text-sm font-semibold text-[var(--text-primary)]">
          Subscriptions & memberships
        </h2>
        {summary?.subscriptions && summary.subscriptions.length > 0 ? (
          <div className="space-y-2">
            {summary.subscriptions.map((sub) => (
              <div
                key={sub.id}
                className="flex flex-wrap items-center justify-between gap-3 rounded border border-[var(--border-subtle)] bg-[var(--bg-canvas)] px-3 py-2.5 text-xs"
              >
                <div>
                  <span className="font-semibold capitalize text-[var(--text-primary)]">
                    {sub.plan_slug}
                  </span>
                  <span className="ml-2 font-mono text-[var(--text-muted)]">
                    {sub.cancel_at_period_end ? "Ends at period close" : "Subscription"}
                  </span>
                </div>
                <div className="flex items-center gap-3">
                  <span className="font-mono text-[var(--text-secondary)]">
                    {sub.status} {sub.cancel_at_period_end ? "(cancels at period end)" : ""}
                  </span>
                  {sub.status === "active" && !sub.cancel_at_period_end && (
                    <button
                      type="button"
                      onClick={() => cancelSub(sub.id)}
                      className="rounded border border-rose-500/40 px-2.5 py-1 text-xs text-rose-300 hover:bg-rose-500/10"
                    >
                      Cancel at period end
                    </button>
                  )}
                </div>
              </div>
            ))}
          </div>
        ) : (
          <p className="text-xs text-[var(--text-muted)]">No active Whop subscriptions yet.</p>
        )}
      </section>

      {/* Double-Entry Credit Ledger */}
      <section className="overflow-hidden rounded border border-[var(--border-subtle)] bg-[var(--bg-surface)]">
        <div className="border-b border-[var(--border-subtle)] px-4 py-3">
          <h2 className="text-sm font-semibold text-[var(--text-primary)]">
            Immutable credit ledger
          </h2>
        </div>
        <div className="overflow-x-auto">
          <table className="w-full border-collapse text-left text-xs">
            <thead>
              <tr className="border-b border-[var(--border-subtle)] bg-[var(--bg-canvas)] text-[var(--text-secondary)]">
                <th className="px-4 py-2 font-medium">Timestamp</th>
                <th className="px-4 py-2 font-medium">Entry type</th>
                <th className="px-4 py-2 font-medium">Description</th>
                <th className="px-4 py-2 font-medium text-right">Delta</th>
                <th className="px-4 py-2 font-medium text-right">Balance</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-[var(--border-subtle)] font-mono">
              {(summary?.ledger || []).map((entry) => (
                <tr key={entry.id}>
                  <td className="px-4 py-2 text-[var(--text-muted)]">
                    {new Date(entry.created_at).toLocaleString()}
                  </td>
                  <td className="px-4 py-2 text-[var(--text-secondary)]">{entry.entry_type}</td>
                  <td className="px-4 py-2 font-sans text-[var(--text-primary)]">
                    {entry.description}
                  </td>
                  <td
                    className={`px-4 py-2 text-right font-semibold ${
                      entry.delta >= 0 ? "text-emerald-400" : "text-rose-400"
                    }`}
                  >
                    {entry.delta >= 0 ? `+${entry.delta}` : entry.delta}
                  </td>
                  <td className="px-4 py-2 text-right text-[var(--text-primary)]">
                    {entry.balance_after}
                  </td>
                </tr>
              ))}
              {(!summary?.ledger || summary.ledger.length === 0) && (
                <tr>
                  <td colSpan={5} className="px-4 py-6 text-center font-sans text-[var(--text-muted)]">
                    No ledger transactions recorded yet.
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </section>
    </AppShell>
  );
}
