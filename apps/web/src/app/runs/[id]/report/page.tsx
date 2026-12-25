"use client";

import React, { useEffect, useState } from "react";
import Link from "next/link";
import { useParams } from "next/navigation";
import { CheckCircle2, Copy, Download, ShieldCheck, ShieldX, Users } from "lucide-react";
import { AppShell } from "@/components/AppShell";
import { RunSubnav } from "@/components/RunSubnav";
import { ProvenanceBadge, SeverityBadge } from "@/components/ProvenanceBadge";
import { findingDisplay } from "@/lib/findingDisplay";
import { apiFetch } from "@/lib/api";

interface RunDetail {
  contract_version?: number;
  id: string;
  status: string;
  mode: string;
  agent_count: number;
  actual_cost_usd: number;
  credits_reserved: number;
  credits_settled: number;
  manifest_verified: boolean;
  manifest_status: string;
  manifest_scope?: "complete" | "partial" | null;
  app_brief?: {
    purpose?: string;
    summary?: string;
    app_type?: string;
    primary_audiences?: string[];
  } | null;
  coverage_map: Array<{ engine: string; status: string; reason: string | null }>;
  evidence_expired_at?: string | null;
}

interface FindingRow {
  id: string;
  engine: string;
  category: string;
  title: string;
  summary: string;
  provenance: string;
  severity: string;
  confidence: number | null;
  independent_verification?: string;
  status: string;
  regression_state: string;
  disposition?: string;
  affected?: { url?: string; selector?: string };
}

interface FindingPage {
  contract_version?: number;
  manifest_verified?: boolean;
  total: number;
  counts: { all: number; engine: Record<string, number>; disposition: Record<string, number>; severity: Record<string, number> };
  findings: FindingRow[];
}

const EXPORT_FORMATS = [
  { fmt: "html", label: "Standalone HTML" },
  { fmt: "sarif", label: "SARIF (GitHub)" },
  { fmt: "junit", label: "JUnit XML" },
  { fmt: "csv", label: "CSV Matrix" },
  { fmt: "json", label: "Full JSON" },
] as const;

export default function RunReportPage() {
  const { id } = useParams<{ id: string }>();
  return <RunReport key={id} runId={id} />;
}

function RunReport({ runId }: { runId: string }) {
  const [run, setRun] = useState<RunDetail | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [engineFilter, setEngineFilter] = useState("all");
  const [disposition, setDisposition] = useState("all");
  const [severityFilter, setSeverityFilter] = useState("all");
  const [page, setPage] = useState(0);
  const [list, setList] = useState<FindingPage | null>(null);
  const pageSize = 40;
  const [taskTitle, setTaskTitle] = useState("Validate primary checkout or signup flow");
  const [taskInstructions, setTaskInstructions] = useState(
    "Complete the primary task on the application as a first-time user and report any step where you hesitated or could not proceed."
  );
  const [shareUrl, setShareUrl] = useState<string | null>(null);
  const [creatingLink, setCreatingLink] = useState(false);

  useEffect(() => {
    let active = true;
    apiFetch<RunDetail>(`/api/runs/${runId}?findings_limit=0`)
      .then(data => {
        if (active) setRun(data);
      })
      .catch((e: Error) => { if (active) setError(e.message); });
    return () => { active = false; };
  }, [runId]);

  useEffect(() => {
    let active = true;
    const query = new URLSearchParams({ limit: String(pageSize), offset: String(page * pageSize) });
    for (const [name, value] of Object.entries({ disposition, engine: engineFilter, severity: severityFilter })) {
      if (value !== "all") query.set(name, value);
    }
    apiFetch<FindingPage>(`/api/runs/${runId}/findings?${query}`)
      .then(data => {
        if (active) setList({ ...data, findings: data.findings.map(row => findingDisplay(data, row))
          .filter(row => disposition === "all" || row.disposition === disposition) });
      })
      .catch((e: Error) => { if (active) setError(e.message); });
    return () => { active = false; };
  }, [runId, page, disposition, engineFilter, severityFilter]);

  const handleCreateCompanion = async (e: React.FormEvent) => {
    e.preventDefault();
    setCreatingLink(true);
    setError(null);
    try {
      const res = await apiFetch<{ share_token: string; share_url: string }>(
        `/api/runs/${runId}/human-companion`,
        {
          method: "POST",
          body: JSON.stringify({ task_title: taskTitle, task_instructions: taskInstructions }),
        }
      );
      setShareUrl(res.share_url);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to create companion validation link.");
    } finally {
      setCreatingLink(false);
    }
  };

  const total = list?.total ?? 0;
  const uniqueEngines = Object.keys(list?.counts.engine ?? {}).sort();

  return (
    <AppShell title="Run report, coverage map & exports">
      {runId && <RunSubnav runId={runId} />}

      {error && (
        <div className="mb-4 rounded border border-rose-500/40 bg-rose-500/10 p-3 text-sm text-rose-300">
          {error}
        </div>
      )}

      {/* Executive Summary + Cryptographic Manifest Status */}
      <section className="mb-6 grid gap-4 lg:grid-cols-3">
        <div className="rounded border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-5 lg:col-span-2">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h2 className="text-sm font-semibold text-[var(--text-primary)]">
              Application intelligence summary
            </h2>
            <span className="font-mono text-xs text-[var(--text-muted)]">
              Mode: {run?.mode || "—"} · Agents: {run?.agent_count ?? 0} · Cost: $
              {(run?.actual_cost_usd ?? 0).toFixed(3)}
            </span>
          </div>
          <p className="mt-2 text-sm text-[var(--text-secondary)]">
            {run?.app_brief?.purpose || run?.app_brief?.summary ||
              "Automated application intelligence brief will populate once discovery finishes."}
          </p>
          <div className="mt-4 flex flex-wrap items-center gap-2">
            {run?.manifest_verified ? (
              <span className="inline-flex items-center gap-1.5 rounded border border-emerald-500/40 bg-emerald-500/10 px-2.5 py-1 text-xs font-medium text-emerald-400">
                <ShieldCheck className="h-3.5 w-3.5" />
                {run.manifest_scope === "partial" ? "Signed partial evidence verified" : "Signed evidence manifest verified"}
              </span>
            ) : (
              <span className="inline-flex items-center gap-1.5 rounded border border-amber-500/40 bg-amber-500/10 px-2.5 py-1 text-xs font-medium text-amber-300">
                <ShieldX className="h-3.5 w-3.5" />
                Manifest status: {run?.manifest_status || "Pending"}
              </span>
            )}
            <span className="font-mono text-xs text-[var(--text-muted)]">
              Credits settled: {run?.credits_settled ?? 0} / {run?.credits_reserved ?? 0} reserved
            </span>
          </div>
        </div>

        {/* All 8 Exports */}
        <div className="rounded border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-5">
          <h2 className="mb-3 text-sm font-semibold text-[var(--text-primary)]">
            Download report exports
          </h2>
          <div className="grid grid-cols-2 gap-2">
            {EXPORT_FORMATS.map((item) => (
              <a
                key={item.fmt}
                href={`/api/runs/${runId}/export/${item.fmt}`}
                target="_blank"
                rel="noreferrer"
                className="inline-flex items-center justify-between rounded border border-[var(--border-subtle)] bg-[var(--bg-canvas)] px-2.5 py-1.5 text-xs text-[var(--text-primary)] hover:border-[var(--border-strong)] hover:bg-[var(--bg-elevated)]"
              >
                <span className="truncate">{item.label}</span>
                <Download className="h-3 w-3 shrink-0 text-[var(--text-muted)]" />
              </a>
            ))}
          </div>
        </div>
      </section>

      {/* 9-Engine Coverage & Applicability Map */}
      <section className="mb-6 rounded border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-5">
        <div className="mb-3 flex items-center justify-between">
          <h2 className="text-sm font-semibold text-[var(--text-primary)]">
            9-engine coverage & applicability map
          </h2>
          <span className="font-mono text-xs text-[var(--text-muted)]">
            {(run?.coverage_map || []).length} engines reported
          </span>
        </div>
        <div className="grid gap-2.5 sm:grid-cols-2 lg:grid-cols-3">
          {(run?.coverage_map || []).map((c) => (
            <div
              key={c.engine}
              className="rounded border border-[var(--border-subtle)] bg-[var(--bg-canvas)] p-3"
            >
              <div className="flex items-center justify-between gap-2">
                <span className="font-mono text-xs font-medium text-[var(--text-primary)]">
                  {c.engine}
                </span>
                <span
                  className={`rounded px-2 py-0.5 font-mono text-[10px] ${
                    ["completed", "executed"].includes(c.status)
                      ? "bg-emerald-500/15 text-emerald-400"
                      : ["gated", "blocked", "unauthorized", "partial", "inconclusive"].includes(c.status)
                        ? "bg-amber-500/15 text-amber-300"
                        : "bg-slate-500/20 text-slate-300"
                  }`}
                >
                  {c.status}
                </span>
              </div>
              {c.reason && <p className="mt-1.5 text-xs text-[var(--text-secondary)]">{c.reason}</p>}
            </div>
          ))}
          {(run?.coverage_map || []).length === 0 && (
            <p className="text-xs text-[var(--text-muted)]">Coverage records pending run completion.</p>
          )}
        </div>
      </section>

      {/* Findings Ledger */}
      <section className="mb-6 overflow-hidden rounded border border-[var(--border-subtle)] bg-[var(--bg-surface)]">
        <div className="flex flex-wrap items-center justify-between gap-3 border-b border-[var(--border-subtle)] px-4 py-3">
          <h2 className="text-sm font-semibold text-[var(--text-primary)]">
            Assessment findings ({total}{list && total !== list.counts.all ? ` of ${list.counts.all}` : ""})
          </h2>
          <div className="flex flex-wrap items-center gap-2">
            <p>Repeatable candidates still require independent verification. The signed manifest covers stored evidence.</p>
            <select aria-label="Filter by evidence disposition" value={disposition} onChange={(e) => { setPage(0); setDisposition(e.target.value); }}>
              {["confirmed_defect", "reproduced_candidate", "advisory", "unconfirmed_candidate", "qualitative_observation", "measurement", "testing_limitation", "all"].map((key) => <option key={key} value={key}>{key.replace(/_/g, " ")}</option>)}
            </select>
            <select
              aria-label="Filter by engine"
              value={engineFilter}
              onChange={(e) => { setPage(0); setEngineFilter(e.target.value); }}
              className="rounded border border-[var(--border-subtle)] bg-[var(--bg-canvas)] px-2.5 py-1 text-xs text-[var(--text-primary)]"
            >
              <option value="all">All engines</option>
              {uniqueEngines.map((eng) => (
                <option key={eng} value={eng}>
                  {eng}
                </option>
              ))}
            </select>
            <select
              aria-label="Filter by severity"
              value={severityFilter}
              onChange={(e) => { setPage(0); setSeverityFilter(e.target.value); }}
              className="rounded border border-[var(--border-subtle)] bg-[var(--bg-canvas)] px-2.5 py-1 text-xs text-[var(--text-primary)]"
            >
              <option value="all">All severities</option>
              <option value="critical">Critical</option>
              <option value="high">High</option>
              <option value="medium">Medium</option>
              <option value="low">Low</option>
              <option value="info">Info</option>
            </select>
          </div>
        </div>

        <div className="divide-y divide-[var(--border-subtle)]">
          {total > pageSize && (
            <nav aria-label="Finding pages" className="flex items-center gap-4 px-4 py-2 text-xs">
              <button type="button" disabled={!page} onClick={() => setPage(page - 1)}>Previous</button>
              <span>Page {page + 1} of {Math.ceil(total / pageSize)}</span>
              <button type="button" disabled={(page + 1) * pageSize >= total}
                onClick={() => setPage(page + 1)}>Next</button>
            </nav>
          )}
          {list?.findings.map((f) => (
            <Link
              key={f.id}
              href={`/runs/${runId}/findings/${f.id}`}
              className="flex flex-wrap items-center justify-between gap-3 px-4 py-3 hover:bg-[var(--bg-elevated)]/60"
            >
              <div className="min-w-0 flex-1 space-y-1">
                <div className="flex flex-wrap items-center gap-2">
                  {f.disposition === "confirmed_defect" && <SeverityBadge severity={f.severity} />}
                  <span>{(f.disposition || "unconfirmed_candidate").replaceAll("_", " ")}</span>
                  <ProvenanceBadge provenance={f.provenance} />
                  <span className="font-mono text-[11px] text-[var(--text-muted)]">{f.engine}</span>
                  <span className="truncate text-sm font-medium text-[var(--text-primary)]">
                    {f.title}
                  </span>
                </div>
                <p className="truncate text-xs text-[var(--text-secondary)]">{f.summary}</p>
              </div>
              <div className="flex items-center gap-4">
                <span>{f.independent_verification?.replaceAll("_", " ")}</span>
                <span className="font-mono text-xs text-[var(--text-muted)]">{f.status}</span>
                <span className="text-xs font-medium text-[var(--accent)]">Open workbench</span>
              </div>
            </Link>
          ))}
          {list && list.findings.length === 0 && (
            <div className="px-4 py-8 text-center text-xs text-[var(--text-muted)]">
              {run?.evidence_expired_at ? "The evidence of this run has expired under the workspace's retention setting."
                : list.counts.all ? "No findings match the selected filters." : "No findings are recorded for this run."}
            </div>
          )}
        </div>
      </section>

      {/* Human Companion Validation Share Creator */}
      <section className="rounded border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-5">
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <Users className="h-4 w-4 text-[var(--accent)]" />
            <h2 className="text-sm font-semibold text-[var(--text-primary)]">
              Zero-budget Human Companion Validation
            </h2>
          </div>
          <ProvenanceBadge provenance="human_validated" />
        </div>
        <p className="mb-4 text-xs text-[var(--text-secondary)]">
          Generate a consenting volunteer link so teammates or real users can verify synthetic persona friction findings side by side.
        </p>

        <form onSubmit={handleCreateCompanion} className="grid gap-3 md:grid-cols-2">
          <input
            type="text"
            value={taskTitle}
            onChange={(e) => setTaskTitle(e.target.value)}
            placeholder="Validation task title"
            className="rounded border border-[var(--border-subtle)] bg-[var(--bg-canvas)] px-3 py-2 text-xs text-[var(--text-primary)]"
          />
          <input
            type="text"
            value={taskInstructions}
            onChange={(e) => setTaskInstructions(e.target.value)}
            placeholder="Instructions for consenting volunteer participant"
            className="rounded border border-[var(--border-subtle)] bg-[var(--bg-canvas)] px-3 py-2 text-xs text-[var(--text-primary)]"
          />
          <div className="md:col-span-2 flex flex-wrap items-center gap-3">
            <button
              type="submit"
              disabled={creatingLink}
              className="rounded bg-[var(--accent)] px-4 py-2 text-xs font-medium text-[var(--accent-foreground)] hover:opacity-95 disabled:opacity-60"
            >
              {creatingLink ? "Creating link..." : "Create volunteer share link"}
            </button>
            {shareUrl && (
              <div className="flex items-center gap-2 rounded border border-emerald-500/40 bg-emerald-500/10 px-3 py-1.5 text-xs text-emerald-300">
                <CheckCircle2 className="h-3.5 w-3.5" />
                <a href={shareUrl} className="font-mono underline">
                  {shareUrl}
                </a>
                <button
                  type="button"
                  onClick={() => navigator.clipboard.writeText(shareUrl).catch(() => setError("Copy failed. Select the link to copy it manually."))}
                  aria-label="Copy volunteer share URL"
                  className="ml-1 text-emerald-200 hover:text-white"
                >
                  <Copy className="h-3.5 w-3.5" />
                </button>
              </div>
            )}
          </div>
        </form>
      </section>
    </AppShell>
  );
}
