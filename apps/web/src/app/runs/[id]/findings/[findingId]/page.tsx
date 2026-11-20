"use client";

import React, { useEffect, useState } from "react";
import Link from "next/link";
import { useParams } from "next/navigation";
import { Check, Copy, Download, ShieldCheck } from "lucide-react";
import { AppShell } from "@/components/AppShell";
import { RunSubnav } from "@/components/RunSubnav";
import { ConfidenceMeter, ProvenanceBadge, SeverityBadge } from "@/components/ProvenanceBadge";
import { apiFetch } from "@/lib/api";

interface FindingItem {
  id: string;
  cluster_id: string;
  category: string;
  engine: string;
  title: string;
  summary: string;
  provenance: string;
  severity: string;
  severity_breakdown: Record<string, number | string>;
  confidence: number;
  reproduction: {
    steps?: Array<string | Record<string, unknown>>;
    attempts?: number;
    successes?: number;
    playwright_snippet?: string;
    reproduced_in_fresh_context?: boolean;
  };
  evidence_refs: {
    screenshot_sha256?: string;
    before_screenshot_sha256?: string;
    after_screenshot_sha256?: string;
    trace_sha256?: string;
    har_sha256?: string;
    [key: string]: unknown;
  };
  metrics: Record<string, unknown>;
  affected: {
    url?: string;
    selector?: string;
    viewport?: string;
    browser?: string;
    personas?: string[];
    [key: string]: unknown;
  };
  standards: Record<string, unknown>;
  recommendation: {
    fix?: string;
    root_cause?: string;
    verification_step?: string;
    [key: string]: unknown;
  };
  status: string;
  regression_state: string;
}

interface RunDetail {
  id: string;
  findings: FindingItem[];
}

const TRIAGE_STATUSES = [
  { value: "open", label: "Open" },
  { value: "accepted", label: "Accepted" },
  { value: "fixed", label: "Fixed" },
  { value: "wont_fix", label: "Won't fix" },
  { value: "false_positive", label: "False positive" },
] as const;

export default function FindingWorkbenchPage() {
  const params = useParams<{ id: string; findingId: string }>();
  const runId = params?.id || "";
  const findingId = params?.findingId || "";
  const [finding, setFinding] = useState<FindingItem | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [savingStatus, setSavingStatus] = useState(false);
  const [copiedSpec, setCopiedSpec] = useState(false);

  useEffect(() => {
    if (!runId || !findingId) return;
    apiFetch<RunDetail>(`/api/runs/${runId}`)
      .then((run) => {
        const match = run.findings.find((f) => f.id === findingId) || null;
        if (!match) setError("Finding not found in this run.");
        setFinding(match);
      })
      .catch((e: Error) => setError(e.message));
  }, [runId, findingId]);

  const handleTriage = async (status: string) => {
    if (!finding) return;
    setSavingStatus(true);
    try {
      const updated = await apiFetch<{ id: string; status: string }>(
        `/api/runs/${runId}/findings/${finding.id}`,
        { method: "PATCH", body: JSON.stringify({ status }) }
      );
      setFinding({ ...finding, status: updated.status });
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to update triage status");
    } finally {
      setSavingStatus(false);
    }
  };

  const screenshotSha =
    finding?.evidence_refs?.screenshot_sha256 ||
    finding?.evidence_refs?.after_screenshot_sha256 ||
    finding?.evidence_refs?.before_screenshot_sha256;

  const playwrightCode =
    finding?.reproduction?.playwright_snippet ||
    `// Deterministic Playwright reproduction for finding ${finding?.id || ""}\nimport { test, expect } from "@playwright/test";\n\ntest("${(finding?.title || "finding").replace(/"/g, "'")}", async ({ page }) => {\n  await page.goto("${finding?.affected?.url || "/"}");\n  // Inspect selector: ${finding?.affected?.selector || "document"}\n});`;

  const copySnippet = () => {
    navigator.clipboard.writeText(playwrightCode).catch(() => {});
    setCopiedSpec(true);
    window.setTimeout(() => setCopiedSpec(false), 1800);
  };

  return (
    <AppShell
      title="Evidence workbench"
      actions={
        <Link
          href={`/runs/${runId}/report`}
          className="rounded border border-[var(--border-subtle)] px-2.5 py-1.5 text-xs text-[var(--text-secondary)] hover:bg-[var(--bg-elevated)] hover:text-[var(--text-primary)]"
        >
          Back to report
        </Link>
      }
    >
      {runId && <RunSubnav runId={runId} />}

      {error && (
        <div className="mb-4 rounded border border-rose-500/40 bg-rose-500/10 p-3 text-sm text-rose-300">
          {error}
        </div>
      )}

      {!finding ? (
        <div className="rounded border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-6 text-sm text-[var(--text-muted)]">
          Loading finding telemetry...
        </div>
      ) : (
        <div className="space-y-6">
          {/* Header Card */}
          <section className="rounded border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-5">
            <div className="flex flex-wrap items-start justify-between gap-4">
              <div className="space-y-2">
                <div className="flex flex-wrap items-center gap-2">
                  <SeverityBadge severity={finding.severity} />
                  <ProvenanceBadge provenance={finding.provenance} />
                  <span className="rounded border border-[var(--border-subtle)] bg-[var(--bg-canvas)] px-2 py-0.5 font-mono text-xs text-[var(--text-secondary)]">
                    {finding.engine}
                  </span>
                  <ConfidenceMeter confidence={finding.confidence} />
                </div>
                <h2 className="text-lg font-semibold text-[var(--text-primary)]">{finding.title}</h2>
                <p className="max-w-3xl text-sm text-[var(--text-secondary)]">{finding.summary}</p>
              </div>

              <div className="flex flex-wrap items-center gap-1.5">
                {TRIAGE_STATUSES.map((st) => (
                  <button
                    key={st.value}
                    type="button"
                    disabled={savingStatus}
                    onClick={() => handleTriage(st.value)}
                    className={`rounded border px-2.5 py-1 text-xs font-medium transition-colors ${
                      finding.status === st.value
                        ? "border-[var(--accent)] bg-[var(--accent)] text-[var(--accent-foreground)]"
                        : "border-[var(--border-subtle)] bg-[var(--bg-canvas)] text-[var(--text-secondary)] hover:border-[var(--border-strong)] hover:text-[var(--text-primary)]"
                    }`}
                  >
                    {st.label}
                  </button>
                ))}
              </div>
            </div>

            <div className="mt-4 grid gap-3 border-t border-[var(--border-subtle)] pt-4 text-xs sm:grid-cols-3">
              <div>
                <div className="text-[var(--text-muted)]">Affected URL</div>
                <div className="mt-0.5 truncate font-mono text-[var(--text-primary)]">
                  {finding.affected?.url || "N/A"}
                </div>
              </div>
              <div>
                <div className="text-[var(--text-muted)]">Target selector / component</div>
                <div className="mt-0.5 truncate font-mono text-[var(--text-primary)]">
                  {finding.affected?.selector || "Document level"}
                </div>
              </div>
              <div>
                <div className="text-[var(--text-muted)]">Regression state</div>
                <div className="mt-0.5 font-mono text-[var(--text-primary)]">
                  {finding.regression_state || "new"}
                </div>
              </div>
            </div>
          </section>

          {/* Evidence Visual + Severity Rubric */}
          <div className="grid gap-5 lg:grid-cols-3">
            <section className="rounded border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-4 lg:col-span-2">
              <div className="mb-3 flex items-center justify-between">
                <h3 className="text-sm font-semibold text-[var(--text-primary)]">
                  Captured visual evidence
                </h3>
                {screenshotSha && (
                  <a
                    href={`/api/runs/${runId}/artifacts/${screenshotSha}`}
                    target="_blank"
                    rel="noreferrer"
                    className="inline-flex items-center gap-1 text-xs text-[var(--accent)] hover:underline"
                  >
                    <Download className="h-3.5 w-3.5" />
                    Open raw artifact
                  </a>
                )}
              </div>
              {screenshotSha ? (
                <div className="overflow-hidden rounded border border-[var(--border-subtle)] bg-[var(--bg-canvas)]">
                  <img
                    src={`/api/runs/${runId}/artifacts/${screenshotSha}`}
                    alt={`Screenshot evidence for ${finding.title}`}
                    className="max-h-[460px] w-full object-contain"
                  />
                </div>
              ) : (
                <div className="rounded border border-dashed border-[var(--border-subtle)] bg-[var(--bg-canvas)] p-6 text-xs text-[var(--text-muted)]">
                  No raster screenshot artifact was attached to this finding. Inspect structured HTTP/DOM telemetry below.
                </div>
              )}
            </section>

            <section className="space-y-4 rounded border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-4">
              <div>
                <h3 className="text-sm font-semibold text-[var(--text-primary)]">
                  Severity rubric vs confidence
                </h3>
                <p className="mt-1 text-xs text-[var(--text-secondary)]">
                  Severity measures user & business impact independently from verification confidence.
                </p>
                <dl className="mt-3 space-y-2 text-xs">
                  {Object.entries(finding.severity_breakdown || {}).map(([k, v]) => (
                    <div
                      key={k}
                      className="flex items-center justify-between rounded bg-[var(--bg-canvas)] px-2.5 py-1.5"
                    >
                      <dt className="text-[var(--text-secondary)]">{k.replace(/_/g, " ")}</dt>
                      <dd className="font-mono font-medium text-[var(--text-primary)]">{String(v)}</dd>
                    </div>
                  ))}
                  {Object.keys(finding.severity_breakdown || {}).length === 0 && (
                    <div className="text-[var(--text-muted)]">Deterministic rule-based severity.</div>
                  )}
                </dl>
              </div>

              <div className="border-t border-[var(--border-subtle)] pt-3">
                <h3 className="text-sm font-semibold text-[var(--text-primary)]">Remediation</h3>
                <p className="mt-1.5 text-xs leading-relaxed text-[var(--text-secondary)]">
                  {finding.recommendation?.fix ||
                    finding.recommendation?.root_cause ||
                    "Inspect the failing element, HTTP status, or accessibility attribute referenced in the evidence payload."}
                </p>
                {finding.standards && Object.keys(finding.standards).length > 0 && (
                  <div className="mt-3 rounded bg-[var(--bg-canvas)] p-2.5 font-mono text-[11px] text-[var(--text-secondary)]">
                    {Object.entries(finding.standards).map(([k, v]) => (
                      <div key={k}>
                        {k}: {typeof v === "string" ? v : JSON.stringify(v)}
                      </div>
                    ))}
                  </div>
                )}
              </div>
            </section>
          </div>

          {/* Reproduction Steps & Playwright Export */}
          <div className="grid gap-5 lg:grid-cols-2">
            <section className="rounded border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-4">
              <div className="mb-3 flex items-center justify-between">
                <h3 className="text-sm font-semibold text-[var(--text-primary)]">
                  Deterministic reproduction
                </h3>
                {finding.reproduction?.attempts !== undefined && (
                  <span className="inline-flex items-center gap-1 font-mono text-xs text-emerald-400">
                    <ShieldCheck className="h-3.5 w-3.5" />
                    {finding.reproduction.successes ?? 0}/{finding.reproduction.attempts} fresh contexts
                  </span>
                )}
              </div>
              <ol className="list-decimal space-y-1.5 pl-4 text-xs text-[var(--text-secondary)]">
                {(finding.reproduction?.steps || []).map((step, idx) => (
                  <li key={idx} className="font-mono">
                    {typeof step === "string" ? step : JSON.stringify(step)}
                  </li>
                ))}
                {(!finding.reproduction?.steps || finding.reproduction.steps.length === 0) && (
                  <li className="text-[var(--text-muted)]">
                    Navigate to {finding.affected?.url || "the target route"} and verify the measured telemetry condition.
                  </li>
                )}
              </ol>
            </section>

            <section className="rounded border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-4">
              <div className="mb-3 flex items-center justify-between">
                <h3 className="text-sm font-semibold text-[var(--text-primary)]">
                  Playwright regression spec
                </h3>
                <button
                  type="button"
                  onClick={copySnippet}
                  className="inline-flex items-center gap-1.5 rounded border border-[var(--border-subtle)] px-2.5 py-1 text-xs text-[var(--text-secondary)] hover:bg-[var(--bg-elevated)] hover:text-[var(--text-primary)]"
                >
                  {copiedSpec ? <Check className="h-3.5 w-3.5 text-emerald-400" /> : <Copy className="h-3.5 w-3.5" />}
                  {copiedSpec ? "Copied" : "Copy spec"}
                </button>
              </div>
              <pre className="max-h-60 overflow-auto rounded border border-[var(--border-subtle)] bg-[var(--bg-canvas)] p-3 font-mono text-[11px] text-[var(--text-primary)]">
                {playwrightCode}
              </pre>
            </section>
          </div>

          {/* Raw Measured Evidence JSON */}
          <section className="rounded border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-4">
            <h3 className="mb-2 text-sm font-semibold text-[var(--text-primary)]">
              Measured metrics & evidence payload
            </h3>
            <pre className="max-h-72 overflow-auto rounded border border-[var(--border-subtle)] bg-[var(--bg-canvas)] p-3 font-mono text-[11px] text-[var(--text-secondary)]">
              {JSON.stringify({ metrics: finding.metrics, evidence_refs: finding.evidence_refs }, null, 2)}
            </pre>
          </section>
        </div>
      )}
    </AppShell>
  );
}
