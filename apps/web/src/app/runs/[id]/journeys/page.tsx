"use client";

import React, { useEffect, useState } from "react";
import Link from "next/link";
import { useParams } from "next/navigation";
import { AppShell } from "@/components/AppShell";
import { RunSubnav } from "@/components/RunSubnav";
import { JourneyFunnelChart } from "@/components/Charts";
import { ProvenanceBadge } from "@/components/ProvenanceBadge";
import { apiFetch } from "@/lib/api";

interface RunDetail {
  id: string;
  status: string;
  mode: string;
  agent_count: number;
  summary?: {
    journey_analytics?: {
      completion_rate?: number;
      verified_completions?: number;
      abandoned_count?: number;
      avg_path_efficiency?: number | null;
      avg_frustration?: number;
      abandonment_hotspots?: Array<{ url: string; count: number; top_cause?: string }>;
      step_funnel?: Array<{ step: number; reached: number; frustrated: number }>;
    };
  } | null;
  personas: Array<{
    id: string;
    name: string;
    segment_id: string;
    behavioral_profile: {
      input_modality?: string;
      reading_mode?: string;
      patience_budget_steps?: number;
      device?: { name?: string };
    };
    mission: { goal?: string };
  }>;
  sessions: Array<{
    id: string;
    persona_id: string;
    status: string;
    outcome: string | null;
    outcome_verified: boolean;
    frustration_score: number;
    modeled_human_ms: number;
    measured_latency_ms: number;
    step_count: number;
    abandonment_cause: string | null;
  }>;
}

export default function RunJourneysPage() {
  const params = useParams<{ id: string }>();
  const runId = params?.id || "";
  const [run, setRun] = useState<RunDetail | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!runId) return;
    apiFetch<RunDetail>(`/api/runs/${runId}?findings_limit=0`)
      .then(setRun)
      .catch((e: Error) => setError(e.message));
  }, [runId]);

  const ja = run?.summary?.journey_analytics;
  const sessions = run?.sessions || [];
  const personaById = new Map((run?.personas || []).map((p) => [p.id, p]));

  const derivedFunnel =
    ja?.step_funnel && ja.step_funnel.length > 0
      ? ja.step_funnel
      : Array.from({ length: Math.max(1, Math.min(10, Math.max(...sessions.map((s) => s.step_count), 1))) }, (_, idx) => {
          const step = idx + 1;
          const reached = sessions.filter((s) => s.step_count >= step).length;
          const frustrated = sessions.filter((s) => s.step_count >= step && s.frustration_score >= 0.6).length;
          return { step, reached, frustrated };
        });

  const verifiedCount = ja?.verified_completions ?? sessions.filter((s) => s.outcome_verified).length;
  const completionPct =
    ja?.completion_rate !== undefined
      ? Math.round(ja.completion_rate * 100)
      : sessions.length > 0
        ? Math.round((verifiedCount / sessions.length) * 100)
        : 0;
  const avgFrustration =
    ja?.avg_frustration !== undefined
      ? ja.avg_frustration
      : sessions.length > 0
        ? sessions.reduce((acc, s) => acc + s.frustration_score, 0) / sessions.length
        : 0;

  return (
    <AppShell title="Journeys & friction analytics">
      {runId && <RunSubnav runId={runId} />}

      {error && (
        <div className="mb-4 rounded border border-rose-500/40 bg-rose-500/10 p-3 text-sm text-rose-300">
          {error}
        </div>
      )}

      <div className="mb-5 flex flex-wrap items-center justify-between gap-3 rounded border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-4 py-3">
        <div className="space-y-0.5">
          <p className="text-sm font-medium text-[var(--text-primary)]">
            Synthetic virtual user population analytics
          </p>
          <p className="text-xs text-[var(--text-secondary)]">
            All persona paths reflect mechanically constrained AI agents and are not equivalent to human conversion rates.
          </p>
        </div>
        <ProvenanceBadge provenance="synthetic_behavioral" />
      </div>

      {/* KPI Strip */}
      <div className="mb-6 grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
        <div className="rounded border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-4">
          <div className="text-xs text-[var(--text-secondary)]">Verified mission completion</div>
          <div className="mt-1 font-mono text-2xl font-semibold text-[var(--text-primary)]">
            {completionPct}%
          </div>
          <div className="mt-1 font-mono text-xs text-[var(--text-muted)]">
            {verifiedCount} / {sessions.length} personas verified
          </div>
        </div>
        <div className="rounded border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-4">
          <div className="text-xs text-[var(--text-secondary)]">Mean frustration index</div>
          <div className="mt-1 font-mono text-2xl font-semibold text-[var(--text-primary)]">
            {avgFrustration.toFixed(2)}
          </div>
          <div className="mt-1 text-xs text-[var(--text-muted)]">0.00 smooth to 1.00 abandoned</div>
        </div>
        <div className="rounded border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-4">
          <div className="text-xs text-[var(--text-secondary)]">Abandoned journeys</div>
          <div className="mt-1 font-mono text-2xl font-semibold text-[var(--text-primary)]">
            {ja?.abandoned_count ?? sessions.filter((s) => s.outcome === "abandoned").length}
          </div>
          <div className="mt-1 text-xs text-[var(--text-muted)]">Driven by patience budget or blockers</div>
        </div>
        <div className="rounded border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-4">
          <div className="text-xs text-[var(--text-secondary)]">Path efficiency</div>
          <div className="mt-1 font-mono text-2xl font-semibold text-[var(--text-primary)]">
            {ja?.avg_path_efficiency != null ? `${Math.round(ja.avg_path_efficiency * 100)}%` : "N/A"}
          </div>
          <div className="mt-1 text-xs text-[var(--text-muted)]">Optimal steps vs observed steps</div>
        </div>
      </div>

      {/* Funnel + Abandonment Hotspots */}
      <div className="mb-6 grid gap-4 lg:grid-cols-3">
        <section className="rounded border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-4 lg:col-span-2">
          <div className="mb-3 flex items-center justify-between">
            <h2 className="text-sm font-semibold text-[var(--text-primary)]">
              Step reach & frustration curve
            </h2>
            <span className="font-mono text-xs text-[var(--text-muted)]">
              {sessions.length} sessions
            </span>
          </div>
          <JourneyFunnelChart funnel={derivedFunnel} />
        </section>

        <section className="rounded border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-4">
          <h2 className="mb-3 text-sm font-semibold text-[var(--text-primary)]">
            Abandonment hotspots
          </h2>
          {ja?.abandonment_hotspots && ja.abandonment_hotspots.length > 0 ? (
            <ul className="space-y-2.5">
              {ja.abandonment_hotspots.map((h, i) => (
                <li
                  key={`${h.url}-${i}`}
                  className="rounded border border-[var(--border-subtle)] bg-[var(--bg-canvas)] p-2.5"
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="truncate font-mono text-xs text-[var(--text-primary)]">
                      {h.url}
                    </span>
                    <span className="shrink-0 font-mono text-xs font-semibold text-rose-400">
                      {h.count} drop-offs
                    </span>
                  </div>
                  {h.top_cause && (
                    <p className="mt-1 text-xs text-[var(--text-secondary)]">{h.top_cause}</p>
                  )}
                </li>
              ))}
            </ul>
          ) : (
            <p className="text-xs text-[var(--text-muted)]">
              No recurring abandonment hotspots detected in this run.
            </p>
          )}
        </section>
      </div>

      {/* Persona Comparison Table */}
      <section className="overflow-hidden rounded border border-[var(--border-subtle)] bg-[var(--bg-surface)]">
        <div className="border-b border-[var(--border-subtle)] px-4 py-3">
          <h2 className="text-sm font-semibold text-[var(--text-primary)]">
            Persona journey ledger
          </h2>
        </div>
        <div className="overflow-x-auto">
          <table className="w-full border-collapse text-left text-xs">
            <thead>
              <tr className="border-b border-[var(--border-subtle)] bg-[var(--bg-canvas)] text-[var(--text-secondary)]">
                <th className="px-4 py-2.5 font-medium">Persona</th>
                <th className="px-4 py-2.5 font-medium">Modality / device</th>
                <th className="px-4 py-2.5 font-medium">Outcome</th>
                <th className="px-4 py-2.5 font-medium">Steps</th>
                <th className="px-4 py-2.5 font-medium">Frustration</th>
                <th className="px-4 py-2.5 font-medium">Modeled human time</th>
                <th className="px-4 py-2.5 font-medium">Action</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-[var(--border-subtle)]">
              {sessions.map((s) => {
                const p = personaById.get(s.persona_id);
                return (
                  <tr key={s.id} className="hover:bg-[var(--bg-elevated)]/50">
                    <td className="px-4 py-2.5 font-medium text-[var(--text-primary)]">
                      <div>{p?.name || s.persona_id.slice(0, 8)}</div>
                      {p?.mission?.goal && (
                        <div className="max-w-xs truncate text-[11px] font-normal text-[var(--text-muted)]">
                          {p.mission.goal}
                        </div>
                      )}
                    </td>
                    <td className="px-4 py-2.5 font-mono text-[var(--text-secondary)]">
                      {p?.behavioral_profile?.input_modality || "mouse"} ·{" "}
                      {p?.behavioral_profile?.device?.name || "desktop"}
                    </td>
                    <td className="px-4 py-2.5">
                      <span
                        className={`inline-flex rounded px-2 py-0.5 font-mono text-[11px] ${
                          s.outcome_verified
                            ? "bg-emerald-500/15 text-emerald-400"
                            : s.outcome === "abandoned"
                              ? "bg-rose-500/15 text-rose-400"
                              : "bg-amber-500/15 text-amber-400"
                        }`}
                      >
                        {s.outcome_verified ? "verified" : s.outcome || s.status}
                      </span>
                    </td>
                    <td className="px-4 py-2.5 font-mono text-[var(--text-primary)]">{s.step_count}</td>
                    <td className="px-4 py-2.5 font-mono text-[var(--text-primary)]">
                      {s.frustration_score.toFixed(2)}
                    </td>
                    <td className="px-4 py-2.5 font-mono text-[var(--text-secondary)]">
                      {(s.modeled_human_ms / 1000).toFixed(1)}s
                    </td>
                    <td className="px-4 py-2.5">
                      <Link
                        href={`/runs/${runId}/agents/${s.id}`}
                        className="font-medium text-[var(--accent)] hover:underline"
                      >
                        Inspect replay
                      </Link>
                    </td>
                  </tr>
                );
              })}
              {sessions.length === 0 && (
                <tr>
                  <td colSpan={7} className="px-4 py-8 text-center text-[var(--text-muted)]">
                    No agent sessions recorded yet.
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
