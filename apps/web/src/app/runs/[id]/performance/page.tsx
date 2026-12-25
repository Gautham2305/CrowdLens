"use client";

import React, { useEffect, useState } from "react";
import Link from "next/link";
import { useParams } from "next/navigation";
import { AppShell } from "@/components/AppShell";
import { RunSubnav } from "@/components/RunSubnav";
import { ProvenanceBadge, SeverityBadge } from "@/components/ProvenanceBadge";
import { apiFetch } from "@/lib/api";

interface PerfFinding {
  id: string;
  engine: string;
  title: string;
  summary: string;
  severity: string;
  provenance: string;
  metrics: Record<string, unknown>;
  affected: { url?: string };
}

interface LighthouseScores {
  performance?: number;
  accessibility?: number;
  best_practices?: number;
  seo?: number;
}

interface FieldData {
  available?: boolean;
  reason?: string;
  lcp_p75_ms?: number;
  cls_p75?: number;
  inp_p75_ms?: number;
  data?: { record?: { metrics?: Record<string, { percentiles?: { p75?: number | string } }> } } | null;
}

interface PerformanceMeta {
  lab_vitals?: Array<{
    url: string;
    ttfb?: number;
    fcp?: number;
    lcp?: number;
    ttfb_ms?: number;
    fcp_ms?: number;
    lcp_ms?: number;
    cls?: number;
    transfer_kb?: number;
  }>;
  lighthouse?: Array<{ url?: string; scores?: LighthouseScores }> | LighthouseScores | null;
  field_crux?: FieldData;
  crux?: FieldData;
}

interface RunDetail {
  id: string;
  summary?: {
    performance_meta?: PerformanceMeta;
    performance?: PerformanceMeta;
  } | null;
}

function formatMilliseconds(value?: number) {
  return value === undefined ? "—" : `${Math.round(value)} ms`;
}

export default function RunPerformancePage() {
  const params = useParams<{ id: string }>();
  const runId = params?.id || "";
  const [run, setRun] = useState<RunDetail | null>(null);
  const [perfFindings, setPerfFindings] = useState<PerfFinding[]>([]);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!runId) return;
    apiFetch<RunDetail>(`/api/runs/${runId}?findings_limit=0`)
      .then(setRun)
      .catch((e: Error) => setError(e.message));
    apiFetch<{ findings: PerfFinding[] }>(`/api/runs/${runId}/findings?engine=performance&limit=200`)
      .then((data) => setPerfFindings(data.findings))
      .catch((e: Error) => setError(e.message));
  }, [runId]);

  const perf = run?.summary?.performance_meta ?? run?.summary?.performance;
  const lighthouse = perf?.lighthouse;
  const lh = Array.isArray(lighthouse) ? lighthouse[0]?.scores : lighthouse;
  const crux = perf?.field_crux ?? perf?.crux;
  const field = crux?.data?.record?.metrics;
  const vitals = perf?.lab_vitals || [];

  return (
    <AppShell title="Performance, Web Vitals & CrUX field telemetry">
      {runId && <RunSubnav runId={runId} />}

      {error && (
        <div className="mb-4 rounded border border-rose-500/40 bg-rose-500/10 p-3 text-sm text-rose-300">
          {error}
        </div>
      )}

      {/* Lab Lighthouse vs CrUX Field */}
      <div className="mb-6 grid gap-4 lg:grid-cols-2">
        <section className="rounded border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-4">
          <div className="mb-3 flex items-center justify-between">
            <h2 className="text-sm font-semibold text-[var(--text-primary)]">
              Lab Lighthouse audit
            </h2>
            <ProvenanceBadge provenance="measured" />
          </div>
          {lh ? (
            <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
              {[
                { label: "Performance", val: lh.performance },
                { label: "Accessibility", val: lh.accessibility },
                { label: "Best practices", val: lh.best_practices },
                { label: "SEO", val: lh.seo },
              ].map((s) => (
                <div
                  key={s.label}
                  className="rounded border border-[var(--border-subtle)] bg-[var(--bg-canvas)] p-3"
                >
                  <div className="text-[11px] text-[var(--text-secondary)]">{s.label}</div>
                  <div className="mt-1 font-mono text-xl font-semibold text-[var(--text-primary)]">
                    {s.val !== undefined ? Math.round(s.val) : "—"}
                  </div>
                </div>
              ))}
            </div>
          ) : (
            <p className="text-xs text-[var(--text-muted)]">
              Lighthouse summary not recorded for this run; inspect per-route browser Core Web Vitals below.
            </p>
          )}
        </section>

        <section className="rounded border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-4">
          <div className="mb-3 flex items-center justify-between">
            <h2 className="text-sm font-semibold text-[var(--text-primary)]">
              Chrome UX Report (CrUX) field data
            </h2>
            <ProvenanceBadge provenance="human_validated" />
          </div>
          {crux?.available ? (
            <div className="grid grid-cols-3 gap-3">
              <div className="rounded border border-[var(--border-subtle)] bg-[var(--bg-canvas)] p-3">
                <div className="text-[11px] text-[var(--text-secondary)]">Field LCP (p75)</div>
                <div className="mt-1 font-mono text-lg font-semibold text-[var(--text-primary)]">
                  {field?.largest_contentful_paint?.percentiles?.p75 ?? crux.lcp_p75_ms ?? "—"} ms
                </div>
              </div>
              <div className="rounded border border-[var(--border-subtle)] bg-[var(--bg-canvas)] p-3">
                <div className="text-[11px] text-[var(--text-secondary)]">Field CLS (p75)</div>
                <div className="mt-1 font-mono text-lg font-semibold text-[var(--text-primary)]">
                  {field?.cumulative_layout_shift?.percentiles?.p75 ?? crux.cls_p75 ?? "—"}
                </div>
              </div>
              <div className="rounded border border-[var(--border-subtle)] bg-[var(--bg-canvas)] p-3">
                <div className="text-[11px] text-[var(--text-secondary)]">Field INP (p75)</div>
                <div className="mt-1 font-mono text-lg font-semibold text-[var(--text-primary)]">
                  {field?.interaction_to_next_paint?.percentiles?.p75 ?? crux.inp_p75_ms ?? "—"} ms
                </div>
              </div>
            </div>
          ) : (
            <div className="rounded border border-[var(--border-subtle)] bg-[var(--bg-canvas)] p-3 text-xs text-[var(--text-secondary)]">
              Field telemetry unavailable for this origin ({crux?.reason || "private/localhost target or no CRUX_API_KEY configured"}). Lab measurements remain strictly labeled as synthetic lab telemetry.
            </div>
          )}
        </section>
      </div>

      {/* Per-route Lab Web Vitals Table */}
      <section className="mb-6 overflow-hidden rounded border border-[var(--border-subtle)] bg-[var(--bg-surface)]">
        <div className="border-b border-[var(--border-subtle)] px-4 py-3">
          <h2 className="text-sm font-semibold text-[var(--text-primary)]">
            Measured browser Core Web Vitals by route
          </h2>
        </div>
        <div className="overflow-x-auto">
          <table className="w-full border-collapse text-left text-xs">
            <thead>
              <tr className="border-b border-[var(--border-subtle)] bg-[var(--bg-canvas)] text-[var(--text-secondary)]">
                <th className="px-4 py-2.5 font-medium">Route</th>
                <th className="px-4 py-2.5 font-medium">TTFB</th>
                <th className="px-4 py-2.5 font-medium">FCP</th>
                <th className="px-4 py-2.5 font-medium">LCP</th>
                <th className="px-4 py-2.5 font-medium">CLS</th>
                <th className="px-4 py-2.5 font-medium">Transfer</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-[var(--border-subtle)] font-mono">
              {vitals.map((v, i) => (
                <tr key={`${v.url}-${i}`}>
                  <td className="max-w-xs truncate px-4 py-2.5 text-[var(--text-primary)]">{v.url}</td>
                  <td className="px-4 py-2.5 text-[var(--text-secondary)]">
                    {formatMilliseconds(v.ttfb ?? v.ttfb_ms)}
                  </td>
                  <td className="px-4 py-2.5 text-[var(--text-secondary)]">
                    {formatMilliseconds(v.fcp ?? v.fcp_ms)}
                  </td>
                  <td className="px-4 py-2.5 text-[var(--text-primary)]">
                    {formatMilliseconds(v.lcp ?? v.lcp_ms)}
                  </td>
                  <td className="px-4 py-2.5 text-[var(--text-primary)]">
                    {v.cls !== undefined ? v.cls.toFixed(3) : "—"}
                  </td>
                  <td className="px-4 py-2.5 text-[var(--text-secondary)]">
                    {v.transfer_kb !== undefined ? `${Math.round(v.transfer_kb)} KB` : "—"}
                  </td>
                </tr>
              ))}
              {vitals.length === 0 && (
                <tr>
                  <td colSpan={6} className="px-4 py-6 text-center font-sans text-[var(--text-muted)]">
                    Per-route vitals will appear here after the performance engine completes.
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </section>

      {/* Performance Findings */}
      <section className="rounded border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-4">
        <h2 className="mb-3 text-sm font-semibold text-[var(--text-primary)]">
          Performance regressions & diagnostics ({perfFindings.length})
        </h2>
        <div className="space-y-2.5">
          {perfFindings.map((f) => (
            <Link
              key={f.id}
              href={`/runs/${runId}/findings/${f.id}`}
              className="flex flex-wrap items-center justify-between gap-3 rounded border border-[var(--border-subtle)] bg-[var(--bg-canvas)] p-3 hover:border-[var(--border-strong)]"
            >
              <div className="min-w-0 flex-1">
                <div className="flex items-center gap-2">
                  <SeverityBadge severity={f.severity} />
                  <ProvenanceBadge provenance={f.provenance} />
                  <span className="truncate text-sm font-medium text-[var(--text-primary)]">{f.title}</span>
                </div>
                <p className="mt-1 text-xs text-[var(--text-secondary)]">{f.summary}</p>
              </div>
              <span className="text-xs font-medium text-[var(--accent)]">Inspect evidence</span>
            </Link>
          ))}
          {perfFindings.length === 0 && (
            <p className="text-xs text-[var(--text-muted)]">No performance budget violations flagged.</p>
          )}
        </div>
      </section>
    </AppShell>
  );
}
