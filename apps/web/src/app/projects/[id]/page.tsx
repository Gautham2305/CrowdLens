"use client";

import React, { useState } from "react";
import { useParams } from "next/navigation";
import { AppShell } from "@/components/AppShell";
import { AddEnvironment, Credentials, Schedules, Webhooks } from "@/components/project/Extras";
import { LoadPermission, Ownership, Sandbox } from "@/components/project/Ownership";
import { ScopePanel } from "@/components/project/ScopePanel";
import { ButtonLink, Field, Notice, Ready } from "@/components/ui";
import { useResource } from "@/lib/hooks";
import type { Authority, EnvironmentInfo, ProjectDetail } from "@/lib/project";
import { useSession } from "@/lib/session";

function Settings({ project, env, reload }: { project: ProjectDetail; env: EnvironmentInfo; reload: () => Promise<void> }) {
  const { can } = useSession();
  const authority = useResource<Authority>(can("environment.verify") ? `/api/environments/${env.id}/authority` : null);
  const changed = async () => { await Promise.all([reload(), authority.reload()]); };
  return (
    <>
      <Notice tone="bad">{authority.error}</Notice>
      <Ownership env={env} authority={authority.data} changed={changed} />
      <ScopePanel env={env} changed={changed} />
      <Sandbox env={env} changed={changed} />
      <LoadPermission env={env} authority={authority.data} changed={changed} />
      <Credentials env={env} />
      <Schedules project={project} env={env} />
    </>
  );
}

export default function ProjectDetailPage() {
  const { id } = useParams<{ id: string }>();
  const { can } = useSession();
  const project = useResource<ProjectDetail>(`/api/projects/${id}`);
  const [chosen, setChosen] = useState<string | null>(null);
  const env = project.data?.environments.find((item) => item.id === chosen) ?? project.data?.environments[0];

  return (
    <AppShell title={project.data?.name || "Project"}
      actions={can("run.manage") && <ButtonLink href={`/projects/${id}/new-run`} variant="primary">New run</ButtonLink>}>
      <Ready of={project}>
        {(data) => (
          <div className="grid gap-6 lg:grid-cols-[minmax(0,2fr)_minmax(0,1fr)]">
            <div className="min-w-0 space-y-6">
              {env && (
                <>
                  <Field label="Environment">
                    <select value={env.id} onChange={(event) => setChosen(event.target.value)}>
                      {data.environments.map((item) => <option key={item.id} value={item.id}>{item.name}: {item.base_url}</option>)}
                    </select>
                  </Field>
                  {/* Another environment starts with empty forms and its own requests. */}
                  <Settings key={env.id} project={data} env={env} reload={project.reload} />
                </>
              )}
            </div>
            <div className="min-w-0 space-y-6">
              {can("project.manage") && <AddEnvironment projectId={data.id} added={async (added) => { await project.reload(); setChosen(added); }} />}
              <Webhooks projectId={data.id} />
            </div>
          </div>
        )}
      </Ready>
    </AppShell>
  );
}
