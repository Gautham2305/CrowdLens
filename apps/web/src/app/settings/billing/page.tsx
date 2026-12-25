"use client";

import React, { useEffect, useState } from "react";
import { AppShell } from "@/components/AppShell";
import { Badge, Button, Confirm, Empty, Notice, Outcome, Panel, Ready, Stat, TableScroll } from "@/components/ui";
import { ApiError, apiFetch, post } from "@/lib/api";
import { plural, when, words } from "@/lib/format";
import { useAction, useResource } from "@/lib/hooks";
import { refreshSession, useSession } from "@/lib/session";

interface Plan { name: string; price_usd: number; credits: number; billing_period?: string; max_agents?: number; allow_schedules?: boolean }
interface Summary {
  whop_configured: boolean;
  plan_slug: string;
  entitlements?: { max_agents: number; schedules: boolean };
  credit_balance: number;
  dispute_hold: boolean;
  spendable_credits: number;
  credit_debt: number;
  reserved_credits: number;
  linked_whop_accounts: Array<{ whop_user_id: string; whop_username: string | null }>;
  subscriptions: Array<{ id: string; plan_slug: string; status: string; cancel_at_period_end: boolean }>;
  ledger: Array<{ id: string; entry_type: string; delta: number; balance_after: number; description: string; created_at: string }>;
}
type Checkout = "awaiting_payment" | "paid_pending_credit" | "credited" | "failed" | "expired";

const CHECKOUT: Record<Checkout, { tone: "info" | "good" | "warn" | "bad"; text: string }> = {
  awaiting_payment: { tone: "info", text: "Waiting for the payment provider to confirm your payment. This page updates by itself." },
  paid_pending_credit: { tone: "warn", text: "Your payment arrived, but it needs a manual check before the credits are added. You do not have to pay again." },
  credited: { tone: "good", text: "Paid. Your credits are ready to use." },
  failed: { tone: "bad", text: "The payment did not go through, and no credits were added. You can try again." },
  expired: { tone: "warn", text: "This checkout has expired without a payment. Start a new one below." },
};
const KEY = "crowdlens-checkout";

/** After the return from the provider, only its signed message counts. The page asks for that until it is settled. */
function useCheckout(settled: () => void) {
  const [state, setState] = useState<Checkout | "unknown" | null>(null);
  useEffect(() => {
    const returned = new URLSearchParams(window.location.search).get("checkout") === "returned";
    let id: string | null = null;
    try { id = sessionStorage.getItem(KEY); } catch { /* Storage can be blocked. The ledger below still tells. */ }
    if (!id && !returned) return;
    let active = true, tries = 0, timer: ReturnType<typeof setTimeout>;
    const ask = async () => {
      let next: Checkout | "unknown" = "unknown";
      if (id) {
        try {
          next = (await apiFetch<{ state: Checkout }>(`/api/billing/checkouts/${encodeURIComponent(id)}`)).state;
        } catch (error) {
          if (!(error instanceof ApiError && error.status === 404)) next = "awaiting_payment";
        }
      }
      if (!active) return;
      setState(next);
      if (next === "awaiting_payment" && ++tries < 60) timer = setTimeout(ask, tries < 10 ? 2000 : 10000);
      else if (next !== "awaiting_payment") {
        try { sessionStorage.removeItem(KEY); } catch { /* Nothing was stored. */ }
        settled();
      }
    };
    void ask();
    return () => { active = false; clearTimeout(timer); };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- one conversation per visit
  }, []);
  return state;
}

export default function BillingPage() {
  const { can } = useSession();
  const plans = useResource<{ plans: Record<string, Plan> }>("/api/billing/plans");
  const summary = useResource<Summary>("/api/billing/summary");
  const action = useAction();
  const [linking, setLinking] = useState<"done" | "failed" | null>(null);
  useEffect(() => {
    const query = new URLSearchParams(window.location.search);
    // eslint-disable-next-line react-hooks/set-state-in-effect -- the address is known only in the browser
    setLinking(query.has("whop_linked") ? "done" : query.has("whop_error") ? "failed" : null);
  }, []);
  const checkout = useCheckout(() => { void summary.reload(); void refreshSession(); });

  const buy = (slug: string) => action.run(slug, async () => {
    const res = await post<{ checkout_url: string; checkout_id: string }>("/api/billing/checkout",
      { plan_slug: slug, return_path: "/settings/billing?checkout=returned" });
    if (!res.checkout_url) throw new Error("The payment provider gave no checkout page. Try again in a moment.");
    try { sessionStorage.setItem(KEY, res.checkout_id); } catch { /* The ledger still shows the result. */ }
    window.location.assign(res.checkout_url);
  });
  const link = () => action.run("link", async () => {
    window.location.assign((await post<{ authorize_url: string }>("/api/auth/whop/connect")).authorize_url);
  });
  const cancel = (id: string) => action.run(id, async () => {
    await post(`/api/billing/cancel/${id}`);
    await summary.reload();
    return "The subscription ends with the period that you already paid for.";
  });

  return (
    <AppShell title="Billing and credits">
      <div className="space-y-6">
        {linking && <Notice tone={linking === "done" ? "good" : "bad"}>{linking === "done" ? "Your Whop account is linked." : "The Whop account was not linked. Try again."}</Notice>}
        {checkout && (checkout === "unknown"
          ? <Notice>You came back from the checkout. The list of credit changes below shows when a payment is confirmed.</Notice>
          : <Notice tone={CHECKOUT[checkout].tone}>{CHECKOUT[checkout].text}</Notice>)}
        <Outcome of={action} />
        <Ready of={summary}>
          {(data) => (
            <>
              <dl className="grid gap-4 md:grid-cols-3">
                <Stat label="Credits you can use" value={data.spendable_credits.toLocaleString()}
                  note={data.dispute_hold ? `On hold while a payment dispute is reviewed. Your balance is ${data.credit_balance}.`
                    : data.credit_debt ? `A refund left ${plural(data.credit_debt, "credit")} to make up. New credits cover that first.`
                    : `${plural(data.reserved_credits, "credit")} reserved for runs under way`} />
                <Stat label="Plan" value={words(data.plan_slug)}
                  note={data.entitlements && `Up to ${plural(data.entitlements.max_agents, "persona")} per run. ${data.entitlements.schedules ? "Scheduled runs included." : "No scheduled runs."}`} />
                <div className="stat">
                  <dt className="stat-label">Whop account</dt>
                  <dd className="mt-1 text-sm">{data.linked_whop_accounts.length ? data.linked_whop_accounts[0].whop_username || "Linked" : "Not linked"}</dd>
                  {can("account.link") && <dd className="mt-3"><Button busy={action.busy === "link"} onClick={link}>{data.linked_whop_accounts.length ? "Link another account" : "Link account"}</Button></dd>}
                </div>
              </dl>

              <Panel title="Buy credits" description="One credit lets one persona complete its work in one run. Payment is handled by Whop.">
                {!can("billing.manage") && <Notice className="mb-4">Only the owner of this workspace can buy credits.</Notice>}
                {!data.whop_configured && <Notice tone="warn" className="mb-4">Buying is not available right now.</Notice>}
                <Ready of={plans} rows={1}>
                  {({ plans: offers }) => (
                    <ul className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
                      {Object.entries(offers).filter(([, plan]) => plan.price_usd > 0).map(([slug, plan]) => (
                        <li key={slug} className="obs-subpanel flex flex-col justify-between gap-4 p-4">
                          <div>
                            <h3 className="font-medium">{plan.name}</h3>
                            <p className="mt-1 text-2xl font-semibold">${plan.price_usd}<span className="ml-1 text-sm font-normal text-[var(--text-secondary)]">{plan.billing_period === "one_time" ? "once" : `per ${(plan.billing_period ?? "month").replace(/ly$/, "")}`}</span></p>
                            <p className="mt-1 text-sm text-[var(--text-secondary)]">{plural(plan.credits, "credit")}{plan.max_agents ? `, up to ${plan.max_agents} personas per run` : ""}{plan.allow_schedules ? ", scheduled runs" : ""}</p>
                          </div>
                          <Button variant="primary" disabled={!data.whop_configured || !can("billing.manage") || !!action.busy} busy={action.busy === slug}
                            aria-label={`Buy ${plan.name}`} onClick={() => buy(slug)}>{action.busy === slug ? "Opening checkout…" : "Buy"}</Button>
                        </li>
                      ))}
                    </ul>
                  )}
                </Ready>
              </Panel>

              <Panel title="Subscriptions">
                {!data.subscriptions.length ? <p className="text-sm text-[var(--text-secondary)]">You have no subscription.</p> : (
                  <ul className="space-y-2">
                    {data.subscriptions.map((sub) => (
                      <li key={sub.id} className="obs-subpanel flex flex-wrap items-center justify-between gap-3 p-3 text-sm">
                        <span className="flex items-center gap-2">{words(sub.plan_slug)}
                          <Badge tone={sub.status === "active" ? "good" : sub.status === "past_due" ? "warn" : "neutral"}>{sub.status === "past_due" ? "Payment failed, retrying" : words(sub.status)}</Badge>
                          {sub.cancel_at_period_end && <Badge>Ends with this period</Badge>}
                        </span>
                        {can("billing.manage") && sub.status === "active" && !sub.cancel_at_period_end && (
                          <Confirm trigger="Cancel" label={`Cancel ${words(sub.plan_slug)}`} title="Cancel this subscription?" confirm="Cancel subscription" busy={action.busy === sub.id} onConfirm={() => cancel(sub.id)}>
                            It stays active until the end of the period that you paid for. Credits that you have stay usable.
                          </Confirm>
                        )}
                      </li>
                    ))}
                  </ul>
                )}
              </Panel>

              <Panel title="Credit changes">
                {!data.ledger.length ? <Empty title="No changes yet" /> : (
                  <TableScroll label="Credit changes">
                    <table className="table">
                      <thead><tr><th scope="col">Time</th><th scope="col">What happened</th><th scope="col" className="text-right">Change</th><th scope="col" className="text-right">Balance</th></tr></thead>
                      <tbody>
                        {data.ledger.map((entry) => (
                          <tr key={entry.id}>
                            <td className="whitespace-nowrap">{when(entry.created_at)}</td>
                            <td>{entry.description}</td>
                            <td className={`text-right font-medium tabular-nums ${entry.delta >= 0 ? "text-[var(--good)]" : ""}`}>{entry.delta > 0 ? `+${entry.delta}` : entry.delta}</td>
                            <td className="text-right tabular-nums">{entry.balance_after}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </TableScroll>
                )}
              </Panel>
            </>
          )}
        </Ready>
      </div>
    </AppShell>
  );
}
