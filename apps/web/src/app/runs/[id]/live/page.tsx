"use client";

import React, { useEffect, useMemo, useState } from "react";
import Link from "next/link";
import { useParams } from "next/navigation";
import { AppShell } from "@/components/AppShell";
import { RunTabs, StoppedNotice } from "@/components/RunFrame";
import { type GraphEdgeData, StateGraphCanvas, type StateNodeData } from "@/components/StateGraphCanvas";
import { Badge, ButtonLink, Confirm, Empty, Notice, Panel, Ready } from "@/components/ui";
import { post } from "@/lib/api";
import { plural, words } from "@/lib/format";
import { useAction, useResource } from "@/lib/hooks";
import { type RunDetail, runStatus } from "@/lib/runs";
import { useSession } from "@/lib/session";

interface StepEvent { type: "agent_step"; persona_id: string; step_index: number; state_signature: string; action_type: string }

const PHASES = { discovery: "Reading the site", agents: "Personas at work", engines: "Specialist checks", verification: "Checking the findings again" };
type Phase = keyof typeof PHASES;

export default function LivePage() {
  const { id } = useParams<{ id: string }>();
  return <Live key={id} runId={id} />;
}

function Live({ runId }: { runId: string }) {
  const { can } = useSession();
  const run = useResource<RunDetail & { app_graph?: { states?: StateNodeData[]; edges?: GraphEdgeData[] } | null }>(`/api/runs/${runId}?findings_limit=0`);
  const [phase, setPhase] = useState<Phase | null>(null);
  const [steps, setSteps] = useState<StepEvent[]>([]);
  const [stream, setStream] = useState<string | null>(null);
  const cancel = useAction();
  const status = runStatus(run.data?.status ?? "queued");
  const finished = !!run.data && status.finished;
  const { reload } = run;

  useEffect(() => {
    if (finished) return;
    let latest = 0;
    const source = new EventSource(`/api/runs/${runId}/events`);
    source.onopen = () => setStream(null);
    source.onerror = () => setStream(source.readyState === EventSource.CLOSED ? "Live updates have stopped. The page still asks for the status every few seconds." : "Connecting to live updates again…");
    source.onmessage = (event) => {
      let message: { type?: string; phase?: string };
      try { message = JSON.parse(event.data); } catch { return; }
      if (message.type === "phase" || message.type === "agent_step") {
        // After a reconnection the server can repeat what this page already has.
        const number = Number(event.lastEventId);
        if (number && number <= latest) return;
        latest = number || latest;
      }
      if (message.type === "phase" && message.phase && message.phase in PHASES) { setPhase(message.phase as Phase); void reload(); }
      if (message.type === "agent_step") setSteps((old) => [message as StepEvent, ...old].slice(0, 200));
      if (message.type === "completed") { source.close(); void reload(); }
    };
    const timer = setInterval(() => void reload(), 5000);
    return () => { source.close(); clearInterval(timer); };
  }, [runId, finished, reload]);

  const names = useMemo(() => new Map(run.data?.personas?.map((persona) => [persona.id, persona.name])), [run.data]);
  const latest = useMemo(() => {
    const seen = new Map<string, StepEvent>();
    for (const step of steps) if (!seen.has(step.persona_id)) seen.set(step.persona_id, step);
    return seen;
  }, [steps]);
  const places = useMemo(() => [...latest.values()].map((step) => ({
    persona_id: step.persona_id, persona_name: names.get(step.persona_id) ?? "Persona", state_signature: step.state_signature })), [latest, names]);

  const abort = () => cancel.run("cancel", async () => {
    await post(`/api/runs/${runId}/cancel`);
    await reload();
    return "The run is stopping. Personas that already have a result stay in the report.";
  });

  return (
    <AppShell title="Progress" actions={finished ? <ButtonLink variant="primary" href={`/runs/${runId}/report`}>Open the report</ButtonLink>
      : run.data && can("run.manage") && (
        <Confirm trigger="Stop run" title="Stop this run?" confirm="Stop run" busy={!!cancel.busy} onConfirm={abort}>You pay only for personas that already have a result.</Confirm>)}>
      <RunTabs runId={runId} finished={finished} />
      <Ready of={run}>
        {(data) => {
          const order = Object.keys(PHASES) as Phase[];
          const reached = finished ? order.length : phase ? order.indexOf(phase) : -1;
          return (
            <div className="space-y-6">
              <StopResult error={cancel.error} notice={cancel.notice} />
              {!finished && <Notice tone="warn">{stream}</Notice>}
              <StoppedNotice run={data} />
              {data.status !== "failed" && <Panel title={status.label} description={data.status === "queued" ? "The run starts when a worker is free. You can leave this page." : finished ? undefined : "You can leave this page. The run goes on."}>
                <ol className="grid gap-2 sm:grid-cols-4">
                  {order.map((key, index) => (
                    <li key={key} aria-current={index === reached ? "step" : undefined} className={`border-t-2 pt-2 text-sm ${index < reached ? "border-[var(--good)]" : index === reached ? "border-[var(--accent)] font-medium" : "border-[var(--border-strong)] text-[var(--text-muted)]"}`}>
                      {PHASES[key]}<span className="sr-only">{index < reached ? ", done" : index === reached ? ", now" : ", not yet"}</span>
                    </li>
                  ))}
                </ol>
              </Panel>}
              <Panel title="Pages found">
                {data.app_graph?.states?.length ? <StateGraphCanvas states={data.app_graph.states} edges={data.app_graph.edges ?? []} activeAgents={places} /> : <Empty title={finished ? "No page was recorded" : "No page yet"} />}
              </Panel>
              <Panel title="Personas" description={data.personas?.length ? undefined : `${plural(data.agent_count, "persona")} planned`}>
                {!data.personas?.length ? <Empty title={finished ? "No persona took part" : "They start after the site has been read"} /> : (
                  <ul className="grid gap-2 sm:grid-cols-2">
                    {data.personas.map((persona) => {
                      const session = data.sessions?.find((item) => item.persona_id === persona.id);
                      const step = latest.get(persona.id);
                      return (
                        <li key={persona.id} className="obs-subpanel flex items-start justify-between gap-3 p-3 text-sm">
                          <span className="min-w-0">
                            {session && finished ? <Link className="font-medium hover:underline" href={`/runs/${runId}/agents/${session.id}`}>{persona.name}</Link> : <span className="font-medium">{persona.name}</span>}
                            <span className="block text-xs text-[var(--text-muted)]">{step && !finished ? `Step ${step.step_index}: ${words(step.action_type)}` : persona.mission?.title ?? ""}</span>
                          </span>
                          <Badge tone={session?.outcome_verified ? "good" : "neutral"}>{session?.outcome_verified ? "Reached the goal" : session ? words(session.status) : "Waiting"}</Badge>
                        </li>
                      );
                    })}
                  </ul>
                )}
              </Panel>
            </div>
          );
        }}
      </Ready>
    </AppShell>
  );
}

const StopResult = ({ error, notice }: { error: string | null; notice: string | null }) =>
  error ? <Notice tone="bad">Stopping could not be confirmed. {error}</Notice> : <Notice tone="good">{notice}</Notice>;
