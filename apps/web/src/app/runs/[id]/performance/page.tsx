"use client";

import React from "react";
import Link from "next/link";
import { useParams } from "next/navigation";
import { RunFrame } from "@/components/RunFrame";
import { Empty, Notice, Panel, Ready, Stat, TableScroll } from "@/components/ui";
import { DispositionBadge, SeverityBadge } from "@/components/ProvenanceBadge";
import { findingDisplay } from "@/lib/findingDisplay";
import { plural, words } from "@/lib/format";
import { useResource } from "@/lib/hooks";
import type { RunDetail } from "@/lib/runs";

const ms = (value?: number | null) => (value == null ? "—" : `${Math.round(value)} ms`);
const SCORES = { performance: "Performance", accessibility: "Accessibility", best_practices: "Best practices", seo: "Search engines" };

export default function RunPerformancePage() {
  const { id } = useParams<{ id: string }>();
  return <RunFrame key={id} runId={id} title="Performance">{(run) => <Performance run={run} />}</RunFrame>;
}

interface Row { id: string; title: string; summary: string; severity: string; confidence: number | null; disposition?: string }

function Performance({ run }: { run: RunDetail }) {
  const findings = useResource<{ contract_version?: number; manifest_verified?: boolean; findings: Row[] }>(`/api/runs/${run.id}/findings?engine=performance&limit=200`);
  const perf = run.summary?.performance_meta;
  const vitals = perf?.lab_vitals ?? [];
  const field = perf?.field_crux?.available ? perf.field_crux.data?.record?.metrics : undefined;
  const p75 = (name: string) => field?.[name]?.percentiles?.p75;
  const missed = [...(perf?.limitations ?? []).map((row) => `${row.url} (${words(row.profile).toLowerCase()}): ${words(row.reason).toLowerCase()}`),
    ...(perf?.documents_not_measured ? [`${plural(perf.documents_not_measured, "more page")} beyond the limit of one run`] : [])];
  return (
    <div className="space-y-6">
      <Panel title="Findings">
        <Ready of={findings} rows={1}>
          {(data) => !data.findings.length ? <Empty title="No slow page was found" /> : (
            <ul className="divide-y divide-[var(--border-subtle)]">
              {data.findings.map((item) => findingDisplay(data, item)).map((row) => (
                <li key={row.id}>
                  <Link href={`/runs/${run.id}/findings/${row.id}`} className="block rounded-md px-2 py-3 hover:bg-[var(--bg-elevated)]">
                    <span className="flex gap-2"><DispositionBadge value={row.disposition} /><SeverityBadge severity={row.severity} /></span>
                    <span className="mt-1.5 block text-sm font-medium">{row.title}</span>
                    <span className="mt-0.5 block text-sm text-[var(--text-secondary)]">{row.summary}</span>
                  </Link>
                </li>
              ))}
            </ul>
          )}
        </Ready>
      </Panel>
      <Panel title="Measured in our lab" description="The middle of several loads, on our network and hardware. Your visitors can see other values.">
        {!vitals.length ? <Empty title="No page was measured" /> : (
          <TableScroll label="Lab measurements">
            <table className="table">
              <thead><tr>
                <th scope="col">Page</th><th scope="col">Device</th><th scope="col">First byte</th><th scope="col">First content</th><th scope="col">Main content</th>
                <th scope="col">Layout shift</th><th scope="col">Blocked time</th><th scope="col">Route change</th>
              </tr></thead>
              <tbody>
                {vitals.map((row, index) => (
                  <tr key={index}>
                    <td className="max-w-xs break-all">{row.url}{row.interaction && <span className="block text-xs text-[var(--text-muted)]">After “{row.interaction}”</span>}</td>
                    <td>{words(row.profile)}</td><td>{ms(row.ttfb)}</td><td>{ms(row.fcp)}</td><td>{ms(row.lcp)}</td>
                    <td>{row.cls == null ? "—" : row.cls.toFixed(3)}</td><td>{ms(row.blocking_ms)}</td><td>{ms(row.route_ms)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </TableScroll>
        )}
        {!!missed.length && <Notice tone="warn" className="mt-3">Not measured: {missed.join("; ")}.</Notice>}
      </Panel>
      {(perf?.lighthouse ?? []).filter((report) => report.scores).map((report, index) => (
        <Panel key={index} title="Lighthouse" description={report.url}>
          <dl className="grid gap-4 sm:grid-cols-4">
            {Object.entries(SCORES).map(([key, label]) => <Stat key={key} label={label} value={report.scores?.[key] == null ? "—" : Math.round(report.scores[key])} />)}
          </dl>
        </Panel>
      ))}
      <Panel title="Real visitors in Chrome" description="From the Chrome UX Report of Google. Three of four visits were at least this good.">
        {field ? (
          <dl className="grid gap-4 sm:grid-cols-3">
            <Stat label="Main content" value={p75("largest_contentful_paint") == null ? "—" : `${p75("largest_contentful_paint")} ms`} />
            <Stat label="Reaction to input" value={p75("interaction_to_next_paint") == null ? "—" : `${p75("interaction_to_next_paint")} ms`} />
            <Stat label="Layout shift" value={p75("cumulative_layout_shift") ?? "—"} />
          </dl>
        ) : <p className="text-sm text-[var(--text-secondary)]">Google has no public data for this site, or the data was not requested. That is normal for test copies and small sites.</p>}
      </Panel>
    </div>
  );
}
