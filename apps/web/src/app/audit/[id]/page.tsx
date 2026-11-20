"use client";

import React, { useEffect, useState } from "react";
import Link from "next/link";
import { useParams } from "next/navigation";
import { BrandMark } from "@/components/AppShell";
import { ConfidenceMeter, ProvenanceBadge, SeverityBadge } from "@/components/ProvenanceBadge";
import { apiFetch } from "@/lib/api";

interface PublicAuditData {
  id: string;
  status: string;
  mode: string;
  agent_count: number;
  summary: Record<string, unknown>;
  app_brief?: { application_name?: string; purpose?: string; domain_category?: string } | null;
  personas: Array<{ id: string; name: string; domain_attributes: Record<string, string> }>;
  coverage_map: Array<{ engine: string; status: string; reason: string }>;
  findings: Array<{
    id: string;
    category: string;
    engine: string;
    title: string;
    summary: string;
    provenance: string;
    severity: string;
    confidence: number;
    affected?: { url?: string };
    recommendation?: { summary?: string };
  }>;
}

export default function PublicAuditPage() {
  const params = useParams<{ id: string }>();
  const runId = params?.id;
  const [data, setData] = useState<PublicAuditData | null>(null);
  const [err, setErr] = useState<string | null>(null);

  useEffect(() => {
    if (!runId) return;
    let active = true;
    const poll = async () => {
      try {
        const res = await apiFetch<PublicAuditData>(`/api/audit/${runId}`);
        if (active) setData(res);
        if (active && (res.status === "queued" || res.status === "running")) {
          setTimeout(poll, 2500);
        }
      } catch (e) {
        if (active) setErr(e instanceof Error ? e.message : "Failed to load audit.");
      }
    };
    poll();
    return () => {
      active = false;
    };
  }, [runId]);

  return (
    <div className="min-h-screen bg-[var(--bg-canvas)] text-[var(--text-primary)]">
      <header className="border-b border-[var(--border-subtle)] bg-[var(--bg-surface)]">
        <div className="mx-auto flex h-14 max-w-6xl items-center justify-between px-4 sm:px-6">
          <Link href="/" className="no-underline">
            <BrandMark />
          </Link>
          <Link
            href="/login"
            className="rounded bg-[var(--accent)] px-3 py-1.5 text-xs font-medium text-[var(--accent-foreground)]"
          >
            Unlock 20-agent authenticated runs
          </Link>
        </div>
      </header>

      <main className="mx-auto max-w-6xl space-y-6 p-4 sm:p-6">
        {err && (
          <div className="obs-panel border-[var(--prov-reproduced)] p-4 text-sm text-[var(--prov-reproduced)]">
            {err}
          </div>
        )}
        {!data && !err && (
          <div className="obs-panel p-8 text-sm text-[var(--text-secondary)]">
            Loading Instant Audit scorecard...
          </div>
        )}
        {data && (
          <>
            <div className="obs-panel flex flex-col justify-between gap-4 p-5 sm:flex-row sm:items-center">
              <div>
                <h1 className="text-xl font-semibold">
                  {data.app_brief?.application_name || "Instant Audit"}
                </h1>
                <p className="mt-1 text-sm text-[var(--text-secondary)]">
                  {data.app_brief?.purpose || "Exploring target application in read-only Observe mode..."}
                </p>
              </div>
              <div className="flex items-center gap-3 font-mono text-xs">
                <span className="rounded border border-[var(--border-subtle)] bg-[var(--bg-elevated)] px-2.5 py-1">
                  Status: {data.status}
                </span>
                <span className="rounded border border-[var(--border-subtle)] bg-[var(--bg-elevated)] px-2.5 py-1">
                  Mode: {data.mode}
                </span>
              </div>
            </div>

            {data.personas.length > 0 && (
              <section className="obs-panel p-5">
                <h2 className="text-sm font-semibold">Application-specific adaptive personas</h2>
                <div className="mt-3 grid gap-3 sm:grid-cols-2">
                  {data.personas.map((p) => (
                    <div key={p.id} className="obs-subpanel p-3 text-xs">
                      <div className="font-medium text-[var(--text-primary)]">{p.name}</div>
                      <div className="mt-1 font-mono text-[11px] text-[var(--text-secondary)]">
                        {Object.entries(p.domain_attributes || {})
                          .map(([k, v]) => `${k}=${v}`)
                          .join(" | ")}
                      </div>
                    </div>
                  ))}
                </div>
              </section>
            )}

            <section className="obs-panel p-5">
              <h2 className="text-sm font-semibold">Findings ({data.findings.length})</h2>
              <div className="mt-3 divide-y divide-[var(--border-subtle)]">
                {data.findings.map((f) => (
                  <div key={f.id} className="py-3.5">
                    <div className="flex flex-wrap items-center gap-2">
                      <SeverityBadge severity={f.severity} />
                      <ProvenanceBadge provenance={f.provenance} />
                      <ConfidenceMeter confidence={f.confidence} />
                      <span className="font-mono text-xs text-[var(--text-muted)]">{f.engine}</span>
                    </div>
                    <h3 className="mt-2 text-sm font-semibold">{f.title}</h3>
                    <p className="mt-1 text-xs text-[var(--text-secondary)]">{f.summary}</p>
                    {f.recommendation?.summary && (
                      <p className="mt-1.5 text-xs text-[var(--accent)]">
                        Fix: {f.recommendation.summary}
                      </p>
                    )}
                  </div>
                ))}
                {data.findings.length === 0 && (
                  <p className="py-4 text-xs text-[var(--text-secondary)]">
                    {data.status === "completed"
                      ? "No defects detected during Observe-mode Instant Audit."
                      : "Audit is currently executing; findings will appear as engines complete."}
                  </p>
                )}
              </div>
            </section>

            <section className="obs-panel p-5">
              <h2 className="text-sm font-semibold">Engine coverage &amp; applicability map</h2>
              <div className="mt-3 grid gap-2 sm:grid-cols-3">
                {data.coverage_map.map((c) => (
                  <div key={c.engine} className="obs-subpanel p-3 text-xs">
                    <div className="flex items-center justify-between font-mono">
                      <span className="font-medium text-[var(--text-primary)]">{c.engine}</span>
                      <span className="text-[11px] text-[var(--text-secondary)]">{c.status}</span>
                    </div>
                    <p className="mt-1 text-[11px] text-[var(--text-muted)]">{c.reason}</p>
                  </div>
                ))}
              </div>
            </section>
          </>
        )}
      </main>
    </div>
  );
}
