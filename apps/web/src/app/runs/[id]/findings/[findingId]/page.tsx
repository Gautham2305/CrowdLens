"use client";

import React, { useState } from "react";
import { useParams } from "next/navigation";
import { AppShell } from "@/components/AppShell";
import { checkName, DispositionBadge, dispositionAbout, SeverityBadge } from "@/components/ProvenanceBadge";
import { Button, ButtonLink, Field, Outcome, Panel, Ready } from "@/components/ui";
import { findingDisplay } from "@/lib/findingDisplay";
import { apiFetch } from "@/lib/api";
import { plural, words } from "@/lib/format";
import { useAction, useResource } from "@/lib/hooks";
import { engineName } from "@/lib/runs";
import { useSession } from "@/lib/session";

interface FindingItem {
  id: string;
  engine: string;
  title: string;
  summary: string;
  severity: string;
  severity_breakdown: Record<string, unknown>;
  confidence: number | null;
  disposition?: string;
  independent_verification?: string;
  reproduction: { steps?: unknown[]; attempts?: number; successes?: number; playwright_snippet?: string } | null;
  evidence_refs: Array<{ kind: string; sha256: string }> | Record<string, unknown>;
  metrics: Record<string, unknown>;
  affected: {
    url?: string; selector?: string; target_path?: string[]; personas?: string[]; devices?: string[]; route_count?: number;
    occurrence_count?: number; occurrences?: Array<{ url?: string; viewport?: string; state?: string }>;
  };
  standards: unknown[] | Record<string, unknown>;
  recommendation: { summary?: string; acceptance?: string; reference?: string };
  status: string;
}

const DIGEST = /^[a-f0-9]{64}$/;
const NO_PICTURE: Record<string, string> = {
  withheld_by_policy: "Your workspace does not keep pictures. An owner can allow them in the settings, for new runs.",
  expired_by_retention: "The picture was deleted when the time for keeping evidence ended.",
  none: "This finding has no picture.",
};
const TRIAGE = { open: "Open", accepted: "Accepted, we will fix it", fixed: "Fixed", wont_fix: "We will not fix it", false_positive: "This is wrong" };

function reason(finding: FindingItem) {
  const parts = finding.severity_breakdown ?? {};
  const said = [
    typeof parts.impact === "string" && `it ${parts.impact === "cosmetic or minor" ? "has little effect on the task" : parts.impact}`,
    parts.on_assigned_journey && "it sits on a main journey",
    (finding.affected?.route_count ?? 0) > 1 && `it appears on ${finding.affected.route_count} pages`,
  ].filter(Boolean);
  if (!said.length) return "The impact has not been rated.";
  const text = said.length > 1 ? `${said.slice(0, -1).join(", ")} and ${said[said.length - 1]}` : said[0];
  return `Rated ${finding.severity} because ${text}.${parts.capped_by === "not independently confirmed" ? " The rating is limited until a second check confirms the defect." : ""}`;
}

export default function FindingPage() {
  const { id, findingId } = useParams<{ id: string; findingId: string }>();
  return <FindingView key={findingId} runId={id} findingId={findingId} />;
}

function FindingView({ runId, findingId }: { runId: string; findingId: string }) {
  const { can } = useSession();
  const detail = useResource<{ contract_version?: number; manifest_verified?: boolean; picture?: string; finding: FindingItem }>(`/api/runs/${runId}/findings/${findingId}`);
  const [copied, setCopied] = useState(false);
  const action = useAction();
  const triage = (status: string) => action.run("triage", async () => {
    await apiFetch(`/api/runs/${runId}/findings/${findingId}`, { method: "PATCH", body: JSON.stringify({ status }) });
    await detail.reload();
    return "Saved.";
  });

  return (
    <AppShell title="Finding" actions={<ButtonLink href={`/runs/${runId}/report`}>Back to the report</ButtonLink>}>
      <Ready of={detail}>
        {(data) => {
          const finding = findingDisplay(data, data.finding);
          const refs = (Array.isArray(finding.evidence_refs) ? finding.evidence_refs : []).filter((ref) => DIGEST.test(ref.sha256));
          const image = ["element_crop", "screenshot", "control_location"].flatMap((kind) => refs.filter((ref) => ref.kind === kind))[0]?.sha256;
          const steps = (finding.reproduction?.steps ?? []).filter((step): step is string => typeof step === "string");
          const places = finding.affected?.occurrences ?? [];
          const more = (finding.affected?.occurrence_count ?? places.length) - Math.min(places.length, 12);
          const standards = Array.isArray(finding.standards) ? finding.standards.map(String) : Object.entries(finding.standards ?? {}).map(([key, value]) => `${key}: ${value}`);
          const spec = finding.reproduction?.playwright_snippet;
          const fix = finding.recommendation ?? {};
          return (
            <div className="grid gap-6 lg:grid-cols-[minmax(0,2fr)_minmax(0,1fr)]">
              <div className="min-w-0 space-y-6">
                <Panel>
                  <div className="flex flex-wrap items-center gap-2"><DispositionBadge value={finding.disposition} /><SeverityBadge severity={finding.severity} /></div>
                  <h2 className="mt-3 text-lg font-semibold">{finding.title}</h2>
                  <p className="mt-2 text-sm text-[var(--text-secondary)]">{finding.summary}</p>
                  <p className="mt-3 text-sm text-[var(--text-secondary)]">{reason(finding)}</p>
                </Panel>
                <Panel title="How to fix it">
                  <p className="text-sm">{fix.summary || "No specific advice is available for this finding. Start with the element and the page named here."}</p>
                  {fix.acceptance && <p className="mt-3 text-sm"><strong>Fixed when:</strong> {fix.acceptance}</p>}
                  {fix.reference?.startsWith("https://") && <p className="mt-3 text-sm"><a className="link break-all" href={fix.reference} target="_blank" rel="noreferrer">{fix.reference}</a></p>}
                </Panel>
                <Panel title="What it looks like" actions={image && <a className="link text-sm" href={`/api/runs/${runId}/artifacts/${image}`} target="_blank" rel="noreferrer">Open the image</a>}>
                  {image ? (
                     
                    <img src={`/api/runs/${runId}/artifacts/${image}`} alt={`Visual evidence for ${finding.title}`} className="max-h-[32rem] w-full rounded-md bg-[var(--bg-canvas)] object-contain" />
                  ) : <p className="text-sm text-[var(--text-secondary)]">{NO_PICTURE[data.picture ?? "none"] ?? NO_PICTURE.none}</p>}
                </Panel>
                <Panel title="See it yourself">
                  {steps.length ? <ol className="list-decimal space-y-1.5 pl-5 text-sm">{steps.map((step, index) => <li key={index}>{step}</li>)}</ol>
                    : <p className="text-sm text-[var(--text-secondary)]">No steps that were proved to repeat are stored for this finding.</p>}
                  {!!finding.reproduction?.attempts && <p className="mt-3 text-sm text-[var(--text-secondary)]">Seen in {finding.reproduction.successes ?? 0} of {finding.reproduction.attempts} fresh browsers.</p>}
                </Panel>
                {spec && (
                  <Panel title="Playwright test" description="Fails until the defect is fixed."
                    actions={<Button onClick={() => navigator.clipboard.writeText(spec).then(() => setCopied(true), () => setCopied(false))}>{copied ? "Copied" : "Copy test"}</Button>}>
                    <pre tabIndex={0} aria-label="Test code" className="max-h-80 overflow-auto rounded-md bg-[var(--bg-canvas)] p-3 text-xs">{spec}</pre>
                  </Panel>
                )}
                <details className="panel">
                  <summary className="cursor-pointer text-sm font-medium">Raw evidence</summary>
                  <div className="mt-3 space-y-3">
                    {refs.filter((ref) => ref.kind === "evidence_json").map((ref) => <a key={ref.sha256} className="link block text-sm" href={`/api/runs/${runId}/artifacts/${ref.sha256}`}>Open the signed record</a>)}
                    <pre tabIndex={0} aria-label="Raw evidence" className="max-h-80 overflow-auto rounded-md bg-[var(--bg-canvas)] p-3 text-xs">{JSON.stringify({ metrics: finding.metrics, evidence: finding.evidence_refs }, null, 2)}</pre>
                  </div>
                </details>
              </div>
              <div className="min-w-0 space-y-6">
                <Panel title="Your decision">
                  <Field label="State"><select value={finding.status} disabled={!can("finding.triage") || !!action.busy} onChange={(event) => triage(event.target.value)}>
                    {Object.entries(TRIAGE).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
                  </select></Field>
                  <Outcome of={action} />
                </Panel>
                <Panel title="How sure is this?">
                  <p className="text-sm">{checkName(finding.independent_verification)}</p>
                  <p className="mt-2 text-sm text-[var(--text-secondary)]">{dispositionAbout(finding.disposition)}</p>
                </Panel>
                <Panel title="Where">
                  <dl className="space-y-3 text-sm">
                    <div><dt className="text-xs text-[var(--text-secondary)]">Check</dt><dd>{engineName(finding.engine)}</dd></div>
                    <div><dt className="text-xs text-[var(--text-secondary)]">Page</dt><dd className="break-all">{finding.affected?.url || "Not tied to one page"}</dd></div>
                    <div><dt className="text-xs text-[var(--text-secondary)]">Element</dt><dd className="break-all font-mono text-xs">{finding.affected?.selector || finding.affected?.target_path?.join(" → ") || "The whole page"}</dd></div>
                    {!!finding.affected?.personas?.length && <div><dt className="text-xs text-[var(--text-secondary)]">Met by</dt><dd>{finding.affected.personas.join(", ")}</dd></div>}
                    {!!standards.length && <div><dt className="text-xs text-[var(--text-secondary)]">Standards</dt><dd>{standards.join(", ")}</dd></div>}
                  </dl>
                  {places.length > 1 && (
                    <details className="mt-4">
                      <summary className="cursor-pointer text-sm">Seen in {plural(finding.affected.occurrence_count ?? places.length, "place")}</summary>
                      <ul className="mt-2 space-y-1 text-xs text-[var(--text-secondary)]">
                        {places.slice(0, 12).map((place, index) => <li key={index} className="break-all">{place.url}{place.viewport && `, ${words(place.viewport)}`}{place.state && `, after ${place.state}`}</li>)}
                        {more > 0 && <li>and {more} more</li>}
                      </ul>
                    </details>
                  )}
                </Panel>
              </div>
            </div>
          );
        }}
      </Ready>
    </AppShell>
  );
}
