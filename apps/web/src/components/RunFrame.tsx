"use client";

import React from "react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import { AppShell } from "@/components/AppShell";
import { Notice, Ready } from "@/components/ui";
import { when } from "@/lib/format";
import { useResource } from "@/lib/hooks";
import { type RunDetail, runStatus } from "@/lib/runs";

export function RunTabs({ runId, finished }: { runId: string; finished: boolean }) {
  const pathname = usePathname();
  const tabs = [["live", "Progress"], ...(finished ? [["report", "Report"], ["journeys", "Journeys"], ["performance", "Performance"], ["load", "Load"]] : [])];
  return (
    <nav aria-label="Run" className="mb-6 flex gap-1 overflow-x-auto border-b border-[var(--border-subtle)]">
      {tabs.map(([key, label]) => {
        const href = `/runs/${runId}/${key}`;
        const current = pathname === href;
        return (
          <Link key={key} href={href} aria-current={current ? "page" : undefined}
            className={`-mb-px whitespace-nowrap border-b-2 px-3 py-2 text-sm ${current ? "border-[var(--accent)] font-medium" : "border-transparent text-[var(--text-secondary)] hover:text-[var(--text-primary)]"}`}>
            {label}
          </Link>
        );
      })}
    </nav>
  );
}

/** Why a run failed and what happened to the credits. Older runs have no recorded reason. */
export function StoppedNotice({ run }: { run: RunDetail }) {
  if (run.status !== "failed") return null;
  return (
    <Notice tone="bad" className="mb-4">
      {run.summary?.stopped_reason ?? "This run did not finish."}{" "}
      {run.credits_settled ? "You paid only for personas that already had a result." : "You were not charged."}
    </Notice>
  );
}

/** Every page of one finished run: its title, its tabs, and the run itself. */
export function RunFrame({ runId, title, actions, children }: {
  runId: string; title: string; actions?: React.ReactNode; children: (run: RunDetail, reload: () => Promise<void>) => React.ReactNode;
}) {
  const run = useResource<RunDetail>(`/api/runs/${runId}?findings_limit=0`);
  return (
    <AppShell title={title} actions={actions}>
      <RunTabs runId={runId} finished={!run.data || runStatus(run.data.status).finished} />
      <Ready of={run}>
        {(data) => (
          <>
            {data.created_at && <p className="mb-4 text-sm text-[var(--text-secondary)]">{runStatus(data.status).label}, started {when(data.created_at)}{data.summary?.signed_in_as ? `, signed in as “${data.summary.signed_in_as}”` : ""}</p>}
            <StoppedNotice run={data} />
            {children(data, run.reload)}
          </>
        )}
      </Ready>
    </AppShell>
  );
}
