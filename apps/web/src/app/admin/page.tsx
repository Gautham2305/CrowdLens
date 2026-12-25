"use client";

import React, { useState } from "react";
import { AppShell } from "@/components/AppShell";
import { Badge, Button, Confirm, Empty, Field, Outcome, Panel, Ready, Stat, TableScroll } from "@/components/ui";
import { post } from "@/lib/api";
import { when, words } from "@/lib/format";
import { useAction, useResource } from "@/lib/hooks";
import { modeName, runStatus } from "@/lib/runs";
import { useSession } from "@/lib/session";

interface Overview {
  metrics: { users_count: number; orgs_count: number; active_subscriptions: number; runs_total: number; runs_active: number; total_llm_spend_usd: number; experiment_budget_cap_usd: number };
  spend_by_bucket: Array<{ bucket: string; cost_usd: number; calls: number }>;
  failed_jobs: Array<{ id: string; job_type: string; attempts: number; last_error: string | null; created_at: string }>;
  recent_runs: Array<{ id: string; status: string; mode: string; agent_count: number; actual_cost_usd: number; created_at: string }>;
}
interface Alerts {
  alerts: Array<{ code: string; scope: string; detail: unknown; first_seen_at: string; last_seen_at: string; resolved_at: string | null }>;
  closures: Array<{ org_id: string; state: string; attempts: number; last_error: string | null; created_at: string }>;
}
interface PendingEvents {
  events: Array<{ webhook_id: string; type: string; received: string; payment_id: string | null; workspace: string | null; note: string | null; amount_cents: number | null; currency: string | null }>;
  next_offset: number | null;
}
interface Adjustments {
  solo_limit: number;
  adjustments: Array<{ id: string; org_id: string; delta: number; reason: string; reference: string; status: string; requested_by: string | null; created_at: string }>;
}

const detailText = (value: unknown) => (typeof value === "string" ? value : value ? JSON.stringify(value) : "");

function AlertList() {
  const data = useResource<Alerts>("/api/admin/alerts");
  return (
    <Panel title="Alerts" actions={<Button onClick={() => void data.reload()}>Refresh</Button>}>
      <Ready of={data} rows={1}>
        {({ alerts, closures }) => {
          const stuck = closures.filter((row) => row.last_error);
          return !alerts.length && !stuck.length ? <Empty title="No alert has been raised" /> : (
            <ul className="divide-y divide-[var(--border-subtle)] text-sm">
              {alerts.map((row) => (
                <li key={`${row.code}-${row.scope}-${row.first_seen_at}`} className="flex flex-wrap items-start justify-between gap-2 py-2.5">
                  <span className="min-w-0"><span className="font-medium">{words(row.code)}</span><span className="block break-all text-xs text-[var(--text-muted)]">{row.scope} {detailText(row.detail)}</span></span>
                  <Badge tone={row.resolved_at ? "neutral" : "bad"}>{row.resolved_at ? `Resolved ${when(row.resolved_at)}` : `Open since ${when(row.first_seen_at)}`}</Badge>
                </li>
              ))}
              {stuck.map((row) => (
                <li key={row.org_id} className="flex flex-wrap items-start justify-between gap-2 py-2.5"><span className="min-w-0"><span className="font-medium">Workspace closure is stuck</span><span className="block break-all text-xs text-[var(--text-muted)]">{row.org_id}: {row.last_error}</span></span><Badge tone="bad">{words(row.state)}, {row.attempts} tries</Badge></li>
              ))}
            </ul>
          );
        }}
      </Ready>
    </Panel>
  );
}

function Payments() {
  const [offset, setOffset] = useState(0);
  const [reasons, setReasons] = useState<Record<string, string>>({});
  const data = useResource<PendingEvents>(`/api/admin/billing/pending?offset=${offset}`);
  const action = useAction();
  const settle = (payment: string) => action.run(payment, async () => {
    const result = await post<{ status: string }>("/api/admin/billing/reconcile", { payment_id: payment });
    await data.reload();
    return `Checked with the payment provider: ${words(result.status).toLowerCase()}.`;
  });
  const close = (webhook: string) => action.run(webhook, async () => {
    await post("/api/admin/billing/close-event", { webhook_id: webhook, reason: reasons[webhook] });
    await data.reload();
    return "Closed without a change to credits.";
  });
  return (
    <Panel title="Payments that need a decision" description="Checking asks the provider for the real payment and grants exactly what was paid. Closing keeps the credits as they are.">
      <Ready of={data} rows={1}>
        {({ events, next_offset: next }) => (
          <>
            {!events.length ? <Empty title="Nothing is waiting" /> : (
              <ul className="space-y-3">
                {events.map((row) => (
                  <li key={row.webhook_id} className="obs-subpanel space-y-3 p-3 text-sm">
                    <p>{row.type}, {when(row.received)}{row.amount_cents != null && `, ${(row.amount_cents / 100).toFixed(2)} ${row.currency?.toUpperCase() ?? ""}`}
                      <span className="block break-all text-xs text-[var(--text-muted)]">{row.payment_id ?? row.webhook_id}{row.workspace && `, workspace ${row.workspace}`}{row.note && `: ${row.note}`}</span></p>
                    <div className="flex flex-wrap items-end gap-2">
                      {row.payment_id && <Button variant="primary" busy={action.busy === row.payment_id} onClick={() => settle(row.payment_id!)}>Check with the provider</Button>}
                      <Field label="Reason to close" className="min-w-56 flex-1"><input minLength={8} maxLength={500} value={reasons[row.webhook_id] ?? ""} onChange={(event) => setReasons({ ...reasons, [row.webhook_id]: event.target.value })} /></Field>
                      <Button disabled={(reasons[row.webhook_id] ?? "").trim().length < 8} busy={action.busy === row.webhook_id} onClick={() => close(row.webhook_id)}>Close</Button>
                    </div>
                  </li>
                ))}
              </ul>
            )}
            {(offset > 0 || next !== null) && <div className="mt-3 flex gap-2"><Button disabled={!offset} onClick={() => setOffset(Math.max(0, offset - 50))}>Previous</Button><Button disabled={next === null} onClick={() => setOffset(next ?? offset)}>Next</Button></div>}
          </>
        )}
      </Ready>
      <Outcome of={action} />
    </Panel>
  );
}

function CreditCorrections() {
  const { me } = useSession();
  const data = useResource<Adjustments>("/api/admin/credits/adjustments");
  const blank = { org_id: "", delta: "", reason: "", reference: "" };
  const [form, setForm] = useState(blank);
  const action = useAction();
  const set = (key: keyof typeof form) => (event: React.ChangeEvent<HTMLInputElement>) => setForm({ ...form, [key]: event.target.value });
  const request = (event: React.FormEvent) => {
    event.preventDefault();
    void action.run("request", async () => {
      const result = await post<{ status: string; duplicate: boolean }>("/api/admin/credits/adjustments", { ...form, delta: Number(form.delta) });
      setForm(blank);
      await data.reload();
      return result.duplicate ? "This reference was used before. Nothing changed." : result.status === "applied" ? "Applied." : "Waiting for a second administrator.";
    });
  };
  const decide = (id: string, decision: "approve" | "reject") => action.run(id, async () => {
    const result = await post<{ status: string }>(`/api/admin/credits/adjustments/${id}/${decision}`);
    await data.reload();
    return `${words(result.status)}.`;
  });
  return (
    <Panel title="Credit corrections" description={data.data && `Corrections of more than ${data.data.solo_limit} credits need a second administrator.`}>
      <form onSubmit={request} className="grid gap-3 sm:grid-cols-2">
        <Field label="Workspace ID"><input required value={form.org_id} onChange={set("org_id")} className="font-mono" /></Field>
        <Field label="Credits to add or remove" hint="Use a minus sign to remove"><input required type="number" step={1} value={form.delta} onChange={set("delta")} /></Field>
        <Field label="Reason"><input required minLength={8} maxLength={500} value={form.reason} onChange={set("reason")} /></Field>
        <Field label="Reference" hint="A ticket or payment number. Each one works once."><input required minLength={3} maxLength={100} value={form.reference} onChange={set("reference")} /></Field>
        <div className="sm:col-span-2"><Button type="submit" busy={action.busy === "request"}>Request correction</Button></div>
      </form>
      <Outcome of={action} />
      <Ready of={data} rows={1}>
        {({ adjustments }) => (
          <ul className="mt-4 divide-y divide-[var(--border-subtle)] text-sm">
            {adjustments.map((row) => (
              <li key={row.id} className="flex flex-wrap items-center justify-between gap-2 py-2.5">
                <span className="min-w-0">{row.delta > 0 ? `+${row.delta}` : row.delta} credits: {row.reason}<span className="block break-all text-xs text-[var(--text-muted)]">{row.org_id}, {row.reference}, {when(row.created_at)}</span></span>
                {row.status !== "pending" ? <Badge tone={row.status === "applied" ? "good" : "neutral"}>{words(row.status)}</Badge> : (
                  <span className="flex gap-2">
                    {row.requested_by !== me?.user.id && <Button variant="primary" busy={action.busy === row.id} onClick={() => decide(row.id, "approve")}>Approve</Button>}
                    <Button busy={action.busy === row.id} onClick={() => decide(row.id, "reject")}>Reject</Button>
                  </span>
                )}
              </li>
            ))}
          </ul>
        )}
      </Ready>
    </Panel>
  );
}

export default function AdminPage() {
  return <AppShell title="Operator console"><Console /></AppShell>;
}

function Console() {
  const overview = useResource<Overview>("/api/admin/overview");
  const action = useAction();
  const retry = (id: string) => action.run(id, async () => { await post(`/api/admin/jobs/${id}/retry`); await overview.reload(); return "The job is queued again."; });
  const kill = (id: string) => action.run(id, async () => { await post(`/api/admin/runs/${id}/emergency-kill`); await overview.reload(); return "The run is stopping."; });
  // Each part would only repeat the same refusal.
  if (overview.status === 401 || overview.status === 403) return <Ready of={overview}>{() => null}</Ready>;
  return (
    <div className="space-y-6">
      <Ready of={overview}>
        {({ metrics, spend_by_bucket: spend, failed_jobs: jobs, recent_runs: runs }) => (
          <>
            <dl className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
              <Stat label="Users and workspaces" value={`${metrics.users_count} / ${metrics.orgs_count}`} />
              <Stat label="Active subscriptions" value={metrics.active_subscriptions} />
              <Stat label="Active runs" value={metrics.runs_active} note={`${metrics.runs_total} in total`} />
              <Stat label="Model spend" value={`$${metrics.total_llm_spend_usd.toFixed(2)}`} note={`Limit $${metrics.experiment_budget_cap_usd.toFixed(2)}`} />
            </dl>
            <Outcome of={action} />
            <div className="grid gap-6 lg:grid-cols-2">
              <Panel title="Failed jobs">
                {!jobs.length ? <Empty title="No job has failed" /> : (
                  <ul className="divide-y divide-[var(--border-subtle)] text-sm">
                    {jobs.map((job) => <li key={job.id} className="flex items-start justify-between gap-3 py-2.5"><span className="min-w-0">{words(job.job_type)}, {job.attempts} tries<span className="block break-all text-xs text-[var(--text-muted)]">{job.last_error ?? "No error text"}</span></span><Button busy={action.busy === job.id} onClick={() => retry(job.id)}>Retry</Button></li>)}
                  </ul>
                )}
              </Panel>
              <Panel title="Model spend by purpose">
                {!spend.length ? <Empty title="No model has been called" /> : <ul className="space-y-2 text-sm">{spend.map((row) => <li key={row.bucket} className="flex justify-between gap-3"><span>{words(row.bucket)}</span><span className="tabular-nums">{row.calls} calls, ${row.cost_usd.toFixed(4)}</span></li>)}</ul>}
              </Panel>
            </div>
            <Panel title="Recent runs" description="Customer reports stay private. This list shows only what is needed to operate the service.">
              <TableScroll label="Recent runs">
                <table className="table">
                  <thead><tr><th scope="col">Run</th><th scope="col">Started</th><th scope="col">Mode</th><th scope="col">Status</th><th scope="col">Personas</th><th scope="col">Cost</th><th scope="col"><span className="sr-only">Actions</span></th></tr></thead>
                  <tbody>
                    {runs.map((run) => (
                      <tr key={run.id}>
                        <td className="font-mono text-xs">{run.id.slice(0, 8)}</td><td className="whitespace-nowrap">{when(run.created_at)}</td><td>{modeName(run.mode)}</td>
                        <td><Badge tone={runStatus(run.status).tone}>{runStatus(run.status).label}</Badge></td><td>{run.agent_count}</td><td className="tabular-nums">${run.actual_cost_usd.toFixed(4)}</td>
                        <td className="text-right">{!runStatus(run.status).finished && <Confirm trigger="Stop" label={`Stop run ${run.id.slice(0, 8)}`} title="Stop this customer's run?" confirm="Stop run" busy={action.busy === run.id} onConfirm={() => kill(run.id)}>It ends as soon as its worker notices, and unused credits go back.</Confirm>}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </TableScroll>
            </Panel>
          </>
        )}
      </Ready>
      <AlertList />
      <Payments />
      <CreditCorrections />
    </div>
  );
}
