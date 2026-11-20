"use client";

import React, { useEffect, useState } from "react";
import Link from "next/link";
import { OctagonX, RefreshCw } from "lucide-react";
import { AppShell } from "@/components/AppShell";
import { apiFetch } from "@/lib/api";

interface AdminOverview {
  metrics: {
    users_count: number;
    orgs_count: number;
    active_subscriptions: number;
    runs_total: number;
    runs_active: number;
    total_llm_spend_usd: number;
    experiment_budget_cap_usd: number;
  };
  spend_by_bucket: Array<{ bucket: string; cost_usd: number; calls: number }>;
  failed_jobs: Array<{
    id: string;
    job_type: string;
    run_id: string | null;
    attempts: number;
    last_error: string | null;
    created_at: string;
  }>;
  recent_runs: Array<{
    id: string;
    status: string;
    mode: string;
    agent_count: number;
    actual_cost_usd: number;
    created_at: string;
  }>;
}

export default function FounderAdminConsolePage() {
  const [data, setData] = useState<AdminOverview | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const loadOverview = async () => {
    const res = await apiFetch<AdminOverview>("/api/admin/overview");
    setData(res);
  };

  useEffect(() => {
    let active = true;
    apiFetch<AdminOverview>("/api/admin/overview")
      .then((res) => {
        if (active) setData(res);
      })
      .catch((e: Error) => {
        if (active) setError(e.message);
      });
    return () => {
      active = false;
    };
  }, []);

  const retryJob = async (jobId: string) => {
    setError(null);
    try {
      await apiFetch(`/api/admin/jobs/${jobId}/retry`, { method: "POST" });
      setNotice(`Job ${jobId.slice(0, 8)} re-queued.`);
      await loadOverview();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to requeue job.");
    }
  };

  const emergencyKillRun = async (runId: string) => {
    setError(null);
    try {
      await apiFetch(`/api/admin/runs/${runId}/emergency-kill`, { method: "POST" });
      setNotice(`Emergency kill dispatched for run ${runId.slice(0, 8)}.`);
      await loadOverview();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to kill run.");
    }
  };

  const m = data?.metrics;

  return (
    <AppShell title="Founder admin console">
      {error && (
        <div className="mb-4 rounded border border-rose-500/40 bg-rose-500/10 p-3 text-sm text-rose-300">
          {error}
        </div>
      )}
      {notice && (
        <div className="mb-4 rounded border border-emerald-500/40 bg-emerald-500/10 p-3 text-sm text-emerald-300">
          {notice}
        </div>
      )}

      {/* Platform KPI Strip */}
      <div className="mb-6 grid gap-3 sm:grid-cols-2 lg:grid-cols-5">
        <div className="rounded border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-4">
          <div className="text-xs text-[var(--text-secondary)]">Users / Workspaces</div>
          <div className="mt-1 font-mono text-xl font-semibold text-[var(--text-primary)]">
            {m?.users_count ?? 0} / {m?.orgs_count ?? 0}
          </div>
        </div>
        <div className="rounded border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-4">
          <div className="text-xs text-[var(--text-secondary)]">Active Whop subs</div>
          <div className="mt-1 font-mono text-xl font-semibold text-[var(--text-primary)]">
            {m?.active_subscriptions ?? 0}
          </div>
        </div>
        <div className="rounded border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-4">
          <div className="text-xs text-[var(--text-secondary)]">Runs (active / total)</div>
          <div className="mt-1 font-mono text-xl font-semibold text-[var(--text-primary)]">
            {m?.runs_active ?? 0} / {m?.runs_total ?? 0}
          </div>
        </div>
        <div className="rounded border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-4 sm:col-span-2">
          <div className="text-xs text-[var(--text-secondary)]">
            Global LLM spend vs experiment cap
          </div>
          <div className="mt-1 font-mono text-xl font-semibold text-[var(--text-primary)]">
            ${(m?.total_llm_spend_usd ?? 0).toFixed(4)} / ${(m?.experiment_budget_cap_usd ?? 20).toFixed(2)}
          </div>
        </div>
      </div>

      {/* LLM Spend by Bucket + Failed Jobs */}
      <div className="mb-6 grid gap-4 lg:grid-cols-2">
        <section className="rounded border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-4">
          <h2 className="mb-3 text-sm font-semibold text-[var(--text-primary)]">
            LLM cost ledger by bucket
          </h2>
          <div className="space-y-2 text-xs">
            {(data?.spend_by_bucket || []).map((row) => (
              <div
                key={row.bucket}
                className="flex items-center justify-between rounded bg-[var(--bg-canvas)] px-3 py-2 font-mono"
              >
                <span className="text-[var(--text-primary)]">{row.bucket}</span>
                <span className="text-[var(--text-secondary)]">
                  {row.calls} calls · ${row.cost_usd.toFixed(5)}
                </span>
              </div>
            ))}
            {(!data?.spend_by_bucket || data.spend_by_bucket.length === 0) && (
              <p className="text-[var(--text-muted)]">No billable LLM calls logged yet.</p>
            )}
          </div>
        </section>

        <section className="rounded border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-4">
          <h2 className="mb-3 text-sm font-semibold text-[var(--text-primary)]">
            Failed durable queue jobs ({data?.failed_jobs?.length ?? 0})
          </h2>
          <div className="space-y-2 text-xs">
            {(data?.failed_jobs || []).map((job) => (
              <div
                key={job.id}
                className="flex items-center justify-between gap-3 rounded border border-[var(--border-subtle)] bg-[var(--bg-canvas)] p-2.5"
              >
                <div className="min-w-0">
                  <div className="font-mono text-[var(--text-primary)]">
                    {job.job_type} ({job.attempts} attempts)
                  </div>
                  <div className="truncate text-[var(--text-muted)]">
                    {job.last_error || "Unknown error"}
                  </div>
                </div>
                <button
                  type="button"
                  onClick={() => retryJob(job.id)}
                  className="inline-flex shrink-0 items-center gap-1 rounded border border-[var(--border-subtle)] px-2.5 py-1 text-xs text-[var(--text-primary)] hover:bg-[var(--bg-elevated)]"
                >
                  <RefreshCw className="h-3 w-3" />
                  Retry
                </button>
              </div>
            ))}
            {(!data?.failed_jobs || data.failed_jobs.length === 0) && (
              <p className="text-[var(--text-muted)]">Queue healthy; zero failed jobs.</p>
            )}
          </div>
        </section>
      </div>

      {/* Recent Runs & Emergency Kill */}
      <section className="overflow-hidden rounded border border-[var(--border-subtle)] bg-[var(--bg-surface)]">
        <div className="border-b border-[var(--border-subtle)] px-4 py-3">
          <h2 className="text-sm font-semibold text-[var(--text-primary)]">
            Recent platform runs
          </h2>
        </div>
        <div className="overflow-x-auto">
          <table className="w-full border-collapse text-left text-xs">
            <thead>
              <tr className="border-b border-[var(--border-subtle)] bg-[var(--bg-canvas)] text-[var(--text-secondary)]">
                <th className="px-4 py-2 font-medium">Run ID</th>
                <th className="px-4 py-2 font-medium">Mode</th>
                <th className="px-4 py-2 font-medium">Status</th>
                <th className="px-4 py-2 font-medium">Agents</th>
                <th className="px-4 py-2 font-medium">Cost</th>
                <th className="px-4 py-2 font-medium">Control</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-[var(--border-subtle)] font-mono">
              {(data?.recent_runs || []).map((r) => (
                <tr key={r.id}>
                  <td className="px-4 py-2">
                    <Link href={`/runs/${r.id}/report`} className="text-[var(--accent)] hover:underline">
                      {r.id.slice(0, 8)}
                    </Link>
                  </td>
                  <td className="px-4 py-2 text-[var(--text-secondary)]">{r.mode}</td>
                  <td className="px-4 py-2 text-[var(--text-primary)]">{r.status}</td>
                  <td className="px-4 py-2 text-[var(--text-primary)]">{r.agent_count}</td>
                  <td className="px-4 py-2 text-[var(--text-secondary)]">
                    ${r.actual_cost_usd.toFixed(4)}
                  </td>
                  <td className="px-4 py-2">
                    {r.status === "running" || r.status === "queued" ? (
                      <button
                        type="button"
                        onClick={() => emergencyKillRun(r.id)}
                        className="inline-flex items-center gap-1 rounded bg-rose-600 px-2.5 py-1 font-sans text-xs font-medium text-white hover:bg-rose-500"
                      >
                        <OctagonX className="h-3 w-3" />
                        Kill
                      </button>
                    ) : (
                      <span className="text-[var(--text-muted)]">—</span>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>
    </AppShell>
  );
}
