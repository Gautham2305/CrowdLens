"use client";

import React, { useState } from "react";
import Link from "next/link";
import { Plus, ShieldCheck } from "lucide-react";
import { AppShell } from "@/components/AppShell";
import { Badge, Button, ButtonLink, Empty, Outcome, Panel, Ready, TableScroll } from "@/components/ui";
import { apiFetch } from "@/lib/api";
import { plural, when } from "@/lib/format";
import { useAction, useResource } from "@/lib/hooks";
import { modeName, runStatus } from "@/lib/runs";
import { useSession } from "@/lib/session";

interface ProjectItem {
  id: string;
  name: string;
  primary_url: string;
  environments: Array<{ id: string; name: string; mode: string; is_verified: boolean }>;
}

interface RunSummary {
  id: string;
  project_id: string;
  status: string;
  mode: string;
  agent_count: number;
  created_at: string;
  summary?: { finding_counts?: { total: number | null } };
}

const PAGE = 50;

export default function DashboardPage() {
  const { can } = useSession();
  const projects = useResource<ProjectItem[]>("/api/projects");
  const runs = useResource<RunSummary[]>("/api/runs");
  const [older, setOlder] = useState<RunSummary[]>([]);
  const [end, setEnd] = useState(false);
  const paging = useAction();

  const all = [...(runs.data ?? []), ...older.filter((row) => !runs.data?.some((item) => item.id === row.id))];
  const names = new Map(projects.data?.map((project) => [project.id, project.name]));
  const more = !end && (runs.data?.length ?? 0) === PAGE;

  const loadOlder = () => paging.run("older", async () => {
    const batch = await apiFetch<RunSummary[]>(`/api/runs?before=${encodeURIComponent(all[all.length - 1].id)}`);
    setOlder((previous) => [...previous, ...batch.filter((row) => !previous.some((item) => item.id === row.id))]);
    setEnd(batch.length < PAGE);
  });

  const add = can("project.manage") && (
    <ButtonLink href="/onboarding" variant="primary"><Plus className="h-3.5 w-3.5" aria-hidden />Add project</ButtonLink>
  );

  return (
    <AppShell title="Projects and runs" actions={add}>
      <div className="space-y-6">
        <Panel title="Projects">
          <Ready of={projects} rows={2}>
            {(rows) => !rows.length ? (
              <Empty title="No projects yet" action={add}>Add the address of a web application. CrowdLens starts by reading it only.</Empty>
            ) : (
              <TableScroll label="Projects">
                <table className="table table-stack">
                  <thead><tr><th scope="col">Application</th><th scope="col">Environments</th><th scope="col"><span className="sr-only">Actions</span></th></tr></thead>
                  <tbody>
                    {rows.map((project) => (
                      <tr key={project.id}>
                        <td>
                          <Link href={`/projects/${project.id}`} className="text-lg font-bold hover:underline">{project.name}</Link>
                          <div className="break-all text-xs text-[var(--text-muted)]">{project.primary_url}</div>
                        </td>
                        <td>
                          <div className="flex flex-wrap gap-1.5">
                            {project.environments.map((env) => (
                              <Badge key={env.id} tone={env.is_verified ? "good" : "neutral"}>
                                {env.is_verified && <ShieldCheck className="h-3 w-3" aria-hidden />}
                                {env.name}, {env.is_verified ? modeName(env.mode).toLowerCase() : "not verified"}
                              </Badge>
                            ))}
                          </div>
                        </td>
                        <td className="text-right">
                          {can("run.manage") && <ButtonLink href={`/projects/${project.id}/new-run`} aria-label={`New run of ${project.name}`}>New run</ButtonLink>}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </TableScroll>
            )}
          </Ready>
        </Panel>

        <Panel title="Runs">
          <Ready of={runs}>
            {() => !all.length ? <Empty title="No runs yet">A run sends personas and specialist checks to one environment of a project.</Empty> : (
              <TableScroll label="Runs">
                <table className="table table-stack">
                  <thead>
                    <tr>
                      <th scope="col">Project</th><th scope="col">Started</th><th scope="col">Status</th><th scope="col">Mode</th>
                      <th scope="col">Personas</th><th scope="col">Findings</th><th scope="col"><span className="sr-only">Pages</span></th>
                    </tr>
                  </thead>
                  <tbody>
                    {all.map((run) => {
                      const status = runStatus(run.status);
                      const about = `${names.get(run.project_id) ?? "run"}, ${when(run.created_at)}`;
                      return (
                        <tr key={run.id}>
                          <td><span className="font-semibold">{names.get(run.project_id) ?? "Deleted project"}</span></td>
                          <td data-label="Started" className="whitespace-nowrap">{when(run.created_at)}</td>
                          <td data-label="Status"><Badge tone={status.tone}>{status.label}</Badge></td>
                          <td data-label="Mode">{modeName(run.mode)}</td>
                          <td data-label="Personas">{run.agent_count}</td>
                          <td data-label="Findings">{status.finished ? plural(run.summary?.finding_counts?.total ?? 0, "finding") : "—"}</td>
                          <td>
                            <div className="flex justify-end gap-3">
                              <Link href={`/runs/${run.id}/live`} className="link" aria-label={`Progress of ${about}`}>Progress</Link>
                              {status.finished && <Link href={`/runs/${run.id}/report`} className="link" aria-label={`Report of ${about}`}>Report</Link>}
                            </div>
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </TableScroll>
            )}
          </Ready>
          <Outcome of={paging} />
          {more && <Button className="mt-4" busy={paging.busy === "older"} onClick={loadOlder}>{paging.busy ? "Loading older runs…" : "Load older runs"}</Button>}
        </Panel>
      </div>
    </AppShell>
  );
}
