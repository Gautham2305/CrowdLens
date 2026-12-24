"use client";

import React, { useEffect, useState } from "react";
import Link from "next/link";
import { Plus, ShieldCheck } from "lucide-react";
import { AppShell } from "@/components/AppShell";
import { apiFetch } from "@/lib/api";

interface ProjectItem {
  id: string;
  name: string;
  primary_url: string;
  created_at: string;
  environments: Array<{
    id: string;
    name: string;
    origin_host: string;
    mode: string;
    is_verified: boolean;
    is_sandbox_attested: boolean;
  }>;
}

interface RunSummary {
  id: string;
  project_id: string;
  status: string;
  mode: string;
  agent_count: number;
  actual_cost_usd: number;
  created_at: string;
  summary?: {
    finding_counts?: { total: number; critical: number; high: number };
  };
}

export default function DashboardPage() {
  const [projects, setProjects] = useState<ProjectItem[]>([]);
  const [runs, setRuns] = useState<RunSummary[]>([]);
  const [loading, setLoading] = useState(true);
  const [authError, setAuthError] = useState(false);
  const [error, setError] = useState("");
  const [more, setMore] = useState(false);
  const [paging, setPaging] = useState(false);

  useEffect(() => {
    Promise.all([apiFetch<ProjectItem[]>("/api/projects"), apiFetch<RunSummary[]>("/api/runs")])
      .then(([p, r]) => {
        setProjects(p);
        setRuns(r);
        setMore(r.length === 50);
      })
      .catch((e) => {
        if (e?.status === 401) setAuthError(true);
        else setError("The workspace could not be loaded. Refresh to retry.");
      })
      .finally(() => setLoading(false));
  }, []);

  const loadOlder = async () => {
    if (paging || !runs.length) return;
    setPaging(true);
    setError("");
    try {
      const batch = await apiFetch<RunSummary[]>(`/api/runs?before=${encodeURIComponent(runs[runs.length - 1].id)}`);
      setRuns((previous) => {
        const seen = new Set(previous.map((item) => item.id));
        return [...previous, ...batch.filter((item) => !seen.has(item.id))];
      });
      setMore(batch.length === 50);
    } catch {
      setError("Could not load older runs. Retry or refresh the workspace.");
    } finally {
      setPaging(false);
    }
  };

  return (
    <AppShell
      title="Observatory"
      actions={
        <Link
          href="/onboarding"
          className="inline-flex items-center gap-1.5 rounded bg-[var(--accent)] px-3 py-1.5 text-xs font-medium text-[var(--accent-foreground)] hover:bg-[var(--accent-hover)]"
        >
          <Plus className="h-3.5 w-3.5" />
          New project
        </Link>
      }
    >
      {authError ? (
        <div className="obs-panel p-8 text-center">
          <h2 className="text-lg font-semibold">Sign in to access your workspace</h2>
          <p className="mt-2 text-sm text-[var(--text-secondary)]">
            Authenticate with Google OAuth to create projects, verify domains, and launch 20-agent
            simulations.
          </p>
          <Link
            href="/login"
            className="mt-4 inline-block rounded bg-[var(--accent)] px-4 py-2 text-sm font-medium text-[var(--accent-foreground)]"
          >
            Go to sign in
          </Link>
        </div>
      ) : error && !runs.length ? (
        <p role="alert">{error}</p>
      ) : loading ? (
        <div className="space-y-4">
          <div className="h-28 animate-pulse rounded bg-[var(--bg-surface)]" />
          <div className="h-48 animate-pulse rounded bg-[var(--bg-surface)]" />
        </div>
      ) : (
        <div className="space-y-6">
          {/* Projects Table */}
          <section className="obs-panel overflow-hidden">
            <div className="flex items-center justify-between border-b border-[var(--border-subtle)] px-5 py-3.5">
              <h2 className="text-sm font-semibold">Projects ({projects.length})</h2>
            </div>
            {projects.length === 0 ? (
              <div className="p-8 text-center">
                <p className="text-sm text-[var(--text-secondary)]">
                  No applications registered yet. Add your first URL to discover workflows and launch
                  adaptive personas.
                </p>
                <Link
                  href="/onboarding"
                  className="mt-4 inline-block rounded bg-[var(--accent)] px-4 py-2 text-xs font-medium text-[var(--accent-foreground)]"
                >
                  Create first project
                </Link>
              </div>
            ) : (
              <div className="overflow-x-auto">
                <table className="w-full border-collapse text-left text-sm">
                  <thead>
                    <tr className="border-b border-[var(--border-subtle)] bg-[var(--bg-elevated)] text-xs text-[var(--text-secondary)]">
                      <th className="px-5 py-2.5 font-medium">Application</th>
                      <th className="px-5 py-2.5 font-medium">Environments</th>
                      <th className="px-5 py-2.5 font-medium text-right">Actions</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-[var(--border-subtle)]">
                    {projects.map((p) => (
                      <tr key={p.id} className="hover:bg-[var(--bg-elevated)]/50">
                        <td className="px-5 py-3.5">
                          <Link href={`/projects/${p.id}`} className="font-medium text-[var(--text-primary)] hover:underline">
                            {p.name}
                          </Link>
                          <div className="font-mono text-xs text-[var(--text-muted)]">{p.primary_url}</div>
                        </td>
                        <td className="px-5 py-3.5">
                          <div className="flex flex-wrap gap-1.5">
                            {p.environments.map((e) => (
                              <span
                                key={e.id}
                                className="inline-flex items-center gap-1 rounded border border-[var(--border-subtle)] bg-[var(--bg-canvas)] px-2 py-0.5 font-mono text-[11px]"
                              >
                                {e.is_verified && <ShieldCheck className="h-3 w-3 text-[var(--prov-human)]" />}
                                {e.name}: {e.mode}
                              </span>
                            ))}
                          </div>
                        </td>
                        <td className="px-5 py-3.5 text-right">
                          <Link
                            href={`/projects/${p.id}/new-run`}
                            className="rounded border border-[var(--border-strong)] px-3 py-1.5 text-xs font-medium text-[var(--text-primary)] hover:border-[var(--accent)]"
                          >
                            Launch run
                          </Link>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </section>

          {/* Recent Runs */}
          <section className="obs-panel overflow-hidden">
            <div className="border-b border-[var(--border-subtle)] px-5 py-3.5">
              <h2 className="text-sm font-semibold">Recent simulation runs ({runs.length})</h2>
            </div>
            {runs.length === 0 ? (
              <p className="p-6 text-xs text-[var(--text-muted)]">No simulation runs recorded yet.</p>
            ) : (
              <div className="overflow-x-auto">
                <table className="w-full border-collapse text-left text-xs">
                  <thead>
                    <tr className="border-b border-[var(--border-subtle)] bg-[var(--bg-elevated)] text-[var(--text-secondary)]">
                      <th className="px-5 py-2.5 font-medium">Run ID</th>
                      <th className="px-5 py-2.5 font-medium">Status</th>
                      <th className="px-5 py-2.5 font-medium">Mode</th>
                      <th className="px-5 py-2.5 font-medium">Agents</th>
                      <th className="px-5 py-2.5 font-medium">Findings</th>
                      <th className="px-5 py-2.5 font-medium">Cost</th>
                      <th className="px-5 py-2.5 font-medium text-right">Views</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-[var(--border-subtle)]">
                    {runs.map((r) => (
                      <tr key={r.id} className="hover:bg-[var(--bg-elevated)]/50">
                        <td className="px-5 py-3 font-mono">{r.id.slice(0, 8)}</td>
                        <td className="px-5 py-3 font-mono">{r.status}</td>
                        <td className="px-5 py-3 font-mono">{r.mode}</td>
                        <td className="px-5 py-3 font-mono">{r.agent_count}</td>
                        <td className="px-5 py-3 font-mono">
                          {r.summary?.finding_counts?.total ?? 0} total ({r.summary?.finding_counts?.critical ?? 0} crit)
                        </td>
                        <td className="px-5 py-3 font-mono">${r.actual_cost_usd.toFixed(4)}</td>
                        <td className="px-5 py-3 text-right">
                          <div className="inline-flex gap-2">
                            <Link href={`/runs/${r.id}/live`} className="text-[var(--accent)] hover:underline">
                              Control center
                            </Link>
                            <Link href={`/runs/${r.id}/report`} className="text-[var(--text-primary)] hover:underline">
                              Report
                            </Link>
                          </div>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
            {error && <p role="alert">{error}</p>}
            {more && <button type="button" disabled={paging} className="px-5 py-3 text-sm text-[var(--accent)]"
              onClick={loadOlder}>{paging ? "Loading older runs…" : "Load older runs"}</button>}
          </section>
        </div>
      )}
    </AppShell>
  );
}
