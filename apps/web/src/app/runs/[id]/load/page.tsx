"use client";

import React, { useEffect, useState } from "react";
import Link from "next/link";
import { useParams } from "next/navigation";
import { RunFrame } from "@/components/RunFrame";
import { Badge, Button, Empty, Field, Notice, Outcome, Panel, Ready, Stat } from "@/components/ui";
import { post } from "@/lib/api";
import { plural, when, words } from "@/lib/format";
import { useAction, useResource } from "@/lib/hooks";
import type { Authority } from "@/lib/project";
import type { LoadTestEntry, RunDetail } from "@/lib/runs";
import { useSession } from "@/lib/session";

const ACTIVE = ["queued", "running"];

export default function RunLoadPage() {
  const { id } = useParams<{ id: string }>();
  return <RunFrame key={id} runId={id} title="Load">{(run, reload) => <Load run={run} reload={reload} />}</RunFrame>;
}

function Result({ test }: { test: LoadTestEntry }) {
  const { total_requests: requests, p95_ms: p95, fail_rate: failed, ux_probe_latencies_ms: probes, aborted_reason: reason } = test.metrics ?? {};
  return (
    <Panel title={`${plural(test.target_vus, "visitor")} at once`} actions={<Badge tone={test.status === "completed" ? "good" : ACTIVE.includes(test.status) ? "info" : "warn"}>{words(test.status)}</Badge>}>
      {requests ? (
        <dl className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
          <Stat label="Requests" value={requests.toLocaleString()} />
          <Stat label="95% answered within" value={p95 == null ? "—" : `${Math.round(p95)} ms`} />
          <Stat label="Failed" value={failed == null ? "—" : `${(failed * 100).toFixed(1)}%`} />
          <Stat label="Page opened meanwhile" value={probes?.length ? `${Math.max(...probes)} ms` : "—"} note={probes?.length ? `Slowest of ${plural(probes.length, "load")} in a real browser` : "Not measured"} />
        </dl>
      ) : <p className="text-sm text-[var(--text-secondary)]">{ACTIVE.includes(test.status) ? "The result appears here when the test ends." : "This test has no measurements."}</p>}
      {reason && <Notice tone="warn" className="mt-3">{reason}</Notice>}
      {test.k6_script_text && (
        <details className="mt-4"><summary className="cursor-pointer text-sm">Script</summary>
          <pre tabIndex={0} aria-label="Load script" className="mt-2 max-h-80 overflow-auto rounded-md bg-[var(--bg-canvas)] p-3 text-xs">{test.k6_script_text}</pre></details>
      )}
    </Panel>
  );
}

function Load({ run, reload }: { run: RunDetail; reload: () => Promise<void> }) {
  const { can } = useSession();
  const allowed = can("load.dispatch");
  const authority = useResource<Authority>(allowed ? `/api/environments/${run.environment_id}/authority` : null);
  const [chosen, setForm] = useState<{ target_vus: number | null; duration_seconds: number }>({ target_vus: null, duration_seconds: 20 });
  const form = { ...chosen, target_vus: chosen.target_vus ?? Math.min(10, authority.data?.load_authorizations[0]?.max_vus ?? 10) };
  const action = useAction();
  const tests = run.load_tests ?? [];
  const active = tests.some((test) => ACTIVE.includes(test.status));

  useEffect(() => {
    if (!active) return;
    const timer = setInterval(() => void reload(), 2000);
    return () => clearInterval(timer);
  }, [active, reload]);

  const start = (event: React.FormEvent) => {
    event.preventDefault();
    const grant = authority.data?.load_authorizations[0];
    if (grant) void action.run("start", async () => { await post(`/api/runs/${run.id}/load`, { ...form, authorization_id: grant.id }); await reload(); });
  };
  const stop = () => action.run("stop", async () => {
    const { aborted } = await post<{ aborted: boolean }>(`/api/runs/${run.id}/load/abort`);
    await reload();
    return aborted ? "Stopping. The traffic ends within a few seconds." : "No load test is running.";
  });

  return (
    <div className="space-y-6">
      <Panel title="Test under load" description="CrowdLens repeats the page requests that this run recorded, and opens the site in a real browser at the same time. It shows how the site copes with a short load. It does not find the largest load that it can take."
        actions={active && allowed && <Button variant="danger" busy={action.busy === "stop"} onClick={stop}>Stop the test</Button>}>
        {!allowed ? <p className="text-sm text-[var(--text-secondary)]">Only administrators of this workspace can start a load test.</p> : (
          <Ready of={authority} rows={1}>
            {(data) => {
              const grant = data.load_authorizations[0];
              if (!grant) return <Empty title="Load tests are not allowed for this environment" action={<Link className="btn btn-secondary" href={`/projects/${run.project_id}`}>Open the project</Link>}>The owner can allow them for a sandbox, with a limit and an end time.</Empty>;
              return (
                <form onSubmit={start} className="flex flex-wrap items-end gap-4">
                  <Field label="Visitors at once" hint={`At most ${grant.max_vus}`}><input type="number" required min={1} max={grant.max_vus} value={form.target_vus} onChange={(event) => setForm({ ...form, target_vus: event.target.valueAsNumber })} /></Field>
                  <Field label="Seconds" hint={`10 to ${grant.max_duration_seconds}`}><input type="number" required min={10} max={grant.max_duration_seconds} value={form.duration_seconds} onChange={(event) => setForm({ ...form, duration_seconds: event.target.valueAsNumber })} /></Field>
                  <Button type="submit" variant="primary" className="mb-6" disabled={active} busy={action.busy === "start"}>{active ? "A test is running" : "Start the test"}</Button>
                  <p className="basis-full text-xs text-[var(--text-muted)]">Allowed by {grant.owner_name} until {when(grant.window_end)}.</p>
                </form>
              );
            }}
          </Ready>
        )}
        <Outcome of={action} />
      </Panel>
      {tests.map((test) => <Result key={test.id} test={test} />)}
    </div>
  );
}
