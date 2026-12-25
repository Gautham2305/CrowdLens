"use client";

import React from "react";
import Link from "next/link";
import { useParams } from "next/navigation";
import { JourneyFunnelChart } from "@/components/Charts";
import { RunFrame } from "@/components/RunFrame";
import { Badge, Empty, Notice, Panel, Stat, TableScroll } from "@/components/ui";
import { plural, words } from "@/lib/format";
import { type RunDetail, TERMINATIONS } from "@/lib/runs";

export default function RunJourneysPage() {
  const { id } = useParams<{ id: string }>();
  return <RunFrame key={id} runId={id} title="Journeys">{(run) => <Journeys run={run} />}</RunFrame>;
}

function Journeys({ run }: { run: RunDetail }) {
  const data = run.summary?.journey_analytics;
  const cohort = run.summary?.cohort;
  const coverage = run.summary?.persona_coverage;
  const personas = new Map(run.personas?.map((persona) => [persona.id, persona]));
  const sessions = run.sessions ?? [];
  if (run.evidence_expired_at) return <Panel><Empty title="The evidence of this run has expired" /></Panel>;

  return (
    <div className="space-y-6">
      <Notice>These visitors are simulated. Use them to find obstacles, not to predict how many real people will finish.</Notice>
      {data?.total_sessions !== undefined && (
        <dl className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
          <Stat label="Proved to reach the goal" value={`${data.completed_verified ?? 0} of ${data.total_sessions}`} />
          <Stat label="Left before the end" value={data.abandoned_count ?? 0} />
          <Stat label="Directness of the path" value={data.avg_path_efficiency == null ? "—" : `${Math.round(data.avg_path_efficiency * 100)}%`}
            note={data.path_efficiency_sample ? `From ${plural(data.path_efficiency_sample, "journey")}. 100% is the shortest known path.` : "No finished journey to compare"} />
          <Stat label="Estimated time for a person" value={data.avg_modeled_human_ms ? `${Math.round(data.avg_modeled_human_ms / 1000)} s` : "—"} note="From a model of typing, pointing and reading" />
        </dl>
      )}
      <div className="grid gap-6 lg:grid-cols-2">
        <Panel title="How far they came">
          {data?.step_funnel?.length ? <JourneyFunnelChart funnel={data.step_funnel} /> : <Empty title="No steps were recorded" />}
        </Panel>
        <Panel title="Why they stopped">
          {!cohort ? <Empty title="Not recorded for this run" /> : (
            <ul className="divide-y divide-[var(--border-subtle)] text-sm">
              {Object.entries(cohort.terminations).sort(([, a], [, b]) => b - a).map(([code, count]) => (
                <li key={code} className="flex justify-between gap-3 py-2"><span>{TERMINATIONS[code] ?? words(code)}</span><span className="tabular-nums">{count}</span></li>
              ))}
            </ul>
          )}
          {!!cohort?.untested_seats && <Notice tone="warn" className="mt-3">{plural(cohort.untested_seats, "persona")} did not get a result from the site. You do not pay for them.</Notice>}
        </Panel>
      </div>
      {!!data?.abandon_hotspots?.length && (
        <Panel title="Where they left">
          <ul className="space-y-1.5 text-sm">{data.abandon_hotspots.map((spot) => <li key={spot.url} className="flex justify-between gap-3"><span className="break-all">{spot.url}</span><span className="tabular-nums">{spot.count}</span></li>)}</ul>
        </Panel>
      )}
      <Panel title="Personas" description={coverage && [
        coverage.distinct_goals !== undefined && `${plural(coverage.distinct_goals, "different goal")}.`,
        !!coverage.uncovered?.length && `Not covered by this group: ${coverage.uncovered.map((item) => words(item).toLowerCase()).join(", ")}.`].filter(Boolean).join(" ")}>
        {!sessions.length ? <Empty title="No persona took part" /> : (
          <TableScroll label="Personas">
            <table className="table">
              <thead><tr><th scope="col">Persona</th><th scope="col">Goal</th><th scope="col">Result</th><th scope="col">Steps</th><th scope="col"><span className="sr-only">Details</span></th></tr></thead>
              <tbody>
                {sessions.map((session) => {
                  const persona = personas.get(session.persona_id);
                  const profile = persona?.behavioral_profile;
                  return (
                    <tr key={session.id}>
                      <td>{persona?.name ?? "Persona"}<span className="block text-xs text-[var(--text-muted)]">{[profile?.device?.name, profile?.input_modality].filter(Boolean).map((item) => words(item)).join(", ")}</span></td>
                      <td className="max-w-md">{persona?.mission?.goal_description || persona?.mission?.title || "—"}</td>
                      <td><Badge tone={session.outcome_verified ? "good" : "neutral"}>{session.outcome_verified ? "Reached the goal" : words(session.status)}</Badge>{session.abandonment_cause && <span className="mt-1 block text-xs text-[var(--text-muted)]">{session.abandonment_cause}</span>}</td>
                      <td className="tabular-nums">{session.step_count}</td>
                      <td><Link className="link" href={`/runs/${run.id}/agents/${session.id}`} aria-label={`Steps of ${persona?.name ?? "this persona"}`}>Steps</Link></td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </TableScroll>
        )}
      </Panel>
    </div>
  );
}
