"use client";

import React, { useEffect, useState } from "react";
import Link from "next/link";
import { useParams } from "next/navigation";
import { Download, ShieldCheck, ShieldX } from "lucide-react";
import { checkName, DISPOSITION_KEYS, DispositionBadge, dispositionAbout, dispositionName, SeverityBadge } from "@/components/ProvenanceBadge";
import { RunBoard } from "@/components/RunBoard";
import { RunFrame } from "@/components/RunFrame";
import { Badge, Button, Confirm, Empty, Field, Notice, Outcome, Panel, Ready } from "@/components/ui";
import { findingDisplay } from "@/lib/findingDisplay";
import { apiFetch, post } from "@/lib/api";
import { when, words } from "@/lib/format";
import { useAction, useResource } from "@/lib/hooks";
import { engineName, type RunDetail } from "@/lib/runs";
import { useSession } from "@/lib/session";

interface FindingRow {
  id: string;
  engine: string;
  title: string;
  summary: string;
  severity: string;
  confidence: number | null;
  independent_verification?: string;
  status: string;
  regression_state: string;
  disposition?: string;
  affected?: { url?: string; occurrence_count?: number };
}

interface FindingPage {
  contract_version?: number;
  manifest_verified?: boolean;
  total: number;
  counts: { all: number; engine: Record<string, number>; disposition: Record<string, number>; severity: Record<string, number> };
  findings: FindingRow[];
}

const PAGE = 40;
const FILES: Record<string, { label: string; about: string }> = {
  html: { label: "Web page", about: "One file, readable without an account" },
  pdf: { label: "PDF", about: "For printing or sending" },
  json: { label: "JSON", about: "All data" },
  csv: { label: "CSV", about: "Findings as a table" },
  sarif: { label: "SARIF", about: "For code scanning in GitHub" },
  junit: { label: "JUnit", about: "For CI systems" },
  playwright: { label: "Playwright tests", about: "One test for each confirmed defect" },
  k6: { label: "k6 script", about: "The load test that was run" },
};
const CHECK_STATUS: Record<string, { label: string; tone: "good" | "warn" | "neutral" }> = {
  completed: { label: "Done", tone: "good" }, executed: { label: "Done", tone: "good" }, partial: { label: "Partly done", tone: "warn" },
  inconclusive: { label: "No result", tone: "warn" }, gated: { label: "Needs your permission", tone: "warn" }, blocked: { label: "Blocked", tone: "warn" },
  unauthorized: { label: "Not allowed", tone: "warn" }, inapplicable: { label: "Not run", tone: "neutral" }, skipped: { label: "Not run", tone: "neutral" },
};

function Exports({ runId }: { runId: string }) {
  const { can } = useSession();
  const files = useResource<Array<{ format: string; status: string; reason: string | null }>>(`/api/runs/${runId}/exports`);
  const action = useAction();
  const waiting = files.data?.some((file) => file.status === "queued");
  const { reload } = files;
  useEffect(() => {
    if (!waiting) return;
    const timer = setInterval(() => void reload(), 3000);
    return () => clearInterval(timer);
  }, [waiting, reload]);
  const make = () => action.run("pdf", async () => { await post(`/api/runs/${runId}/exports/pdf`); await reload(); });
  return (
    <Panel title="Download">
      <Ready of={files} rows={2}>
        {(rows) => (
          <ul className="divide-y divide-[var(--border-subtle)] text-sm">
            {rows.map((file) => (
              <li key={file.format} className="flex items-center justify-between gap-3 py-2">
                <div>{FILES[file.format]?.label ?? file.format}<span className="block text-xs text-[var(--text-muted)]">{file.status === "ready" ? FILES[file.format]?.about : file.reason}</span></div>
                {file.status === "ready" ? (
                  <a className="btn btn-secondary" href={`/api/runs/${runId}/export/${file.format}`} target="_blank" rel="noreferrer" aria-label={`Download ${FILES[file.format]?.label ?? file.format}`}>
                    <Download className="h-3.5 w-3.5" aria-hidden />
                  </a>
                ) : (file.status === "on_request" || file.status === "failed") && can("report.export") ? (
                  <Button busy={!!action.busy} onClick={make}>{file.status === "failed" ? "Try again" : "Make PDF"}</Button>
                ) : file.status === "queued" ? <Badge tone="info">In progress</Badge> : null}
              </li>
            ))}
          </ul>
        )}
      </Ready>
      <Outcome of={action} />
    </Panel>
  );
}

interface CompanionTask {
  id: string; task_title: string; expires_at: string | null; open: boolean;
  submissions: Array<{ participant_label: string; completed: boolean; duration_seconds: number; stuck_step_url?: string | null; notes?: string; submitted_at: string }>;
}

function Volunteers({ runId }: { runId: string }) {
  const { can } = useSession();
  const base = `/api/runs/${runId}/human-companion`;
  const tasks = useResource<CompanionTask[]>(base);
  const [form, setForm] = useState({ task_title: "", task_instructions: "", expires_in_days: 7 });
  const [link, setLink] = useState<string | null>(null);
  const action = useAction();
  const create = (event: React.FormEvent) => {
    event.preventDefault();
    void action.run("create", async () => {
      setLink((await post<{ share_url: string }>(base, form)).share_url);
      setForm({ task_title: "", task_instructions: "", expires_in_days: 7 });
      await tasks.reload();
    });
  };
  const close = (id: string) => action.run(id, async () => {
    await apiFetch(`${base}/${id}`, { method: "DELETE" });
    await tasks.reload();
    return "The link no longer works. The answers stay.";
  });
  return (
    <Panel title="Ask real people" description="Send a task to colleagues or customers. Their answers stay apart from everything that CrowdLens found.">
      <Ready of={tasks} rows={1}>
        {(rows) => (
          <ul className="space-y-3">
            {rows.map((task) => (
              <li key={task.id} className="obs-subpanel p-3 text-sm">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span className="font-medium">{task.task_title}</span>
                  <span className="flex items-center gap-2">
                    <Badge tone={task.open ? "good" : "neutral"}>{task.open ? `Open until ${when(task.expires_at)}` : "Closed"}</Badge>
                    {task.open && can("companion.manage") && (
                      <Confirm trigger="Close" label={`Close ${task.task_title}`} title="Close this link?" confirm="Close link" busy={action.busy === task.id} onConfirm={() => close(task.id)}>
                        Nobody can answer through it any more.
                      </Confirm>
                    )}
                  </span>
                </div>
                {!task.submissions.length ? <p className="mt-2 text-[var(--text-secondary)]">No answers yet.</p> : (
                  <ul className="mt-2 space-y-2">
                    {task.submissions.map((answer, index) => (
                      <li key={index} className="border-l-2 border-[var(--border-strong)] pl-3">
                        {answer.participant_label}: {answer.completed ? "finished" : "did not finish"} after {answer.duration_seconds} s
                        {answer.notes && <span className="block text-[var(--text-secondary)]">{answer.notes}</span>}
                        {answer.stuck_step_url && <span className="block break-all font-mono text-xs text-[var(--text-muted)]">Stuck at {answer.stuck_step_url}</span>}
                      </li>
                    ))}
                  </ul>
                )}
              </li>
            ))}
          </ul>
        )}
      </Ready>
      {link && (
        <Notice tone="good" className="mt-4">
          <p>Anyone with this link can answer. It is shown only now.</p>
          <code className="my-2 block break-all text-xs">{link}</code>
          <Button onClick={() => void navigator.clipboard.writeText(link).catch(() => undefined)}>Copy link</Button>
        </Notice>
      )}
      {can("companion.manage") && (
        <form onSubmit={create} className="mt-4 space-y-3 border-t border-[var(--border-subtle)] pt-4">
          <Field label="Task"><input required minLength={3} maxLength={240} value={form.task_title} onChange={(event) => setForm({ ...form, task_title: event.target.value })} placeholder="Find the price of the team plan" /></Field>
          <Field label="What should the person do?" hint="Do not ask for passwords or personal data.">
            <textarea required rows={3} minLength={10} maxLength={2000} value={form.task_instructions} onChange={(event) => setForm({ ...form, task_instructions: event.target.value })} />
          </Field>
          <Field label="Days until the link closes" className="w-44"><input type="number" required min={1} max={30} value={form.expires_in_days} onChange={(event) => setForm({ ...form, expires_in_days: event.target.valueAsNumber })} /></Field>
          <Button type="submit" busy={action.busy === "create"}>Create link</Button>
        </form>
      )}
      <Outcome of={action} />
    </Panel>
  );
}

function Findings({ run }: { run: RunDetail }) {
  const [filter, setFilter] = useState({ disposition: "", engine: "", severity: "" });
  const [page, setPage] = useState(0);
  const query = new URLSearchParams({ limit: String(PAGE), offset: String(page * PAGE) });
  for (const [name, value] of Object.entries(filter)) if (value) query.set(name, value);
  const list = useResource<FindingPage>(`/api/runs/${run.id}/findings?${query}`);
  const choose = (key: keyof typeof filter) => (event: React.ChangeEvent<HTMLSelectElement>) => { setPage(0); setFilter({ ...filter, [key]: event.target.value }); };
  const counts = list.data?.counts;
  const total = list.data?.total ?? 0;
  const rows = list.data?.findings.map((row) => findingDisplay(list.data!, row)).filter((row) => !filter.disposition || row.disposition === filter.disposition) ?? [];

  return (
    <Panel title="Findings" description={filter.disposition ? dispositionAbout(filter.disposition) : "Confirmed defects come first. Read the label of each finding before you act on it."}>
      <div className="mb-4 grid gap-3 sm:grid-cols-3">
        <Field label="Kind of evidence">
          <select value={filter.disposition} onChange={choose("disposition")}>
            <option value="">All</option>
            {DISPOSITION_KEYS.map((key) => <option key={key} value={key}>{dispositionName(key)}{counts ? ` (${counts.disposition[key] ?? 0})` : ""}</option>)}
          </select>
        </Field>
        <Field label="Check">
          <select value={filter.engine} onChange={choose("engine")}>
            <option value="">All</option>
            {Object.keys(counts?.engine ?? {}).sort().map((key) => <option key={key} value={key}>{engineName(key)} ({counts!.engine[key]})</option>)}
          </select>
        </Field>
        <Field label="Severity">
          <select value={filter.severity} onChange={choose("severity")}>
            <option value="">All</option>
            {["critical", "high", "medium", "low", "info", "unrated"].map((key) => <option key={key} value={key}>{key === "unrated" ? "Not rated" : words(key)}{counts ? ` (${counts.severity[key] ?? 0})` : ""}</option>)}
          </select>
        </Field>
      </div>
      <Ready of={list}>
        {() => !rows.length ? (
          <Empty title={run.evidence_expired_at ? "The evidence of this run has expired" : counts?.all ? "No finding matches these filters" : "Nothing found"}>
            {run.evidence_expired_at ? "It was deleted under the retention setting of this workspace." : counts?.all ? undefined : "This does not prove that the site has no problems. See what was checked, and what was not."}
          </Empty>
        ) : (
          <ul className="divide-y divide-[var(--border-subtle)]">
            {rows.map((row) => (
              <li key={row.id}>
                <Link href={`/runs/${run.id}/findings/${row.id}`} className="block rounded-md px-2 py-3 hover:bg-[var(--bg-elevated)]">
                  <span className="flex flex-wrap items-center gap-2">
                    <DispositionBadge value={row.disposition} />
                    {row.disposition !== "testing_limitation" && <SeverityBadge severity={row.severity} />}
                    {row.regression_state === "new" && Object.keys(run.summary?.regression_diff ?? {}).length > 0 && <Badge tone="warn">New since the last run</Badge>}
                    {row.status !== "open" && <Badge>{words(row.status)}</Badge>}
                  </span>
                  <span className="mt-1.5 block text-sm font-medium">{row.title}</span>
                  <span className="mt-0.5 block text-sm text-[var(--text-secondary)]">{row.summary}</span>
                  <span className="mt-1 block text-xs text-[var(--text-muted)]">
                    {engineName(row.engine)}. {checkName(row.independent_verification)}.{(row.affected?.occurrence_count ?? 0) > 1 && ` Seen in ${row.affected!.occurrence_count} places.`}
                  </span>
                </Link>
              </li>
            ))}
          </ul>
        )}
      </Ready>
      {total > PAGE && (
        <nav aria-label="Finding pages" className="mt-4 flex items-center gap-3 text-sm">
          <Button disabled={!page} onClick={() => setPage(page - 1)}>Previous</Button>
          <span>Page {page + 1} of {Math.ceil(total / PAGE)}</span>
          <Button disabled={(page + 1) * PAGE >= total} onClick={() => setPage(page + 1)}>Next</Button>
        </nav>
      )}
    </Panel>
  );
}

export default function RunReportPage() {
  const { id } = useParams<{ id: string }>();
  return <RunFrame key={id} runId={id} title="Report">{(run) => <Report run={run} />}</RunFrame>;
}

function Report({ run }: { run: RunDetail }) {
  const stats = run.summary?.finding_verification;
  const cohort = run.summary?.cohort;
  const totals = [
    ["Confirmed defects", stats?.confirmed_defects], ["Repeated, not confirmed", stats?.reproduced_candidates],
    ["Personas with a result", cohort ? `${cohort.tested_seats} of ${cohort.seats}` : null], ["Credits used", `${run.credits_settled} of ${run.credits_reserved}`],
  ] as const;
  return (
    <div className="grid gap-6 lg:grid-cols-[minmax(0,2fr)_minmax(0,1fr)]">
      <Panel className="lg:col-span-2" title="Where the visitors stopped" description="One piece of line is one step. Open a name to see what this persona did and thought.">
        <RunBoard run={run} />
        {cohort && <p className="hint mt-4">These visitors are simulated. Their numbers are not conversion rates.</p>}
      </Panel>
      <div className="min-w-0 space-y-6">
        <Panel title={run.app_brief?.application_name || "Summary"} description={run.app_brief?.purpose || run.app_brief?.summary}>
          <dl className="grid grid-cols-2 gap-4 sm:grid-cols-4">
            {totals.map(([label, value]) => <div key={label}><dt className="text-xs text-[var(--text-secondary)]">{label}</dt><dd className="mt-1 text-xl font-semibold tabular-nums">{value ?? "—"}</dd></div>)}
          </dl>
          <p className="mt-4 flex items-start gap-2 text-sm text-[var(--text-secondary)]">
            {run.manifest_verified ? <ShieldCheck className="mt-0.5 h-4 w-4 shrink-0 text-[var(--good)]" aria-hidden /> : <ShieldX className="mt-0.5 h-4 w-4 shrink-0 text-[var(--warn)]" aria-hidden />}
            {run.manifest_verified
              ? run.manifest_scope === "partial" ? "The evidence is signed and unchanged. The run stopped early, so it is not complete." : "The evidence is signed and unchanged since the run."
              : run.evidence_expired_at ? "The evidence has been deleted under your retention setting." : `The signature of the evidence could not be checked: ${run.manifest_status}`}
          </p>
        </Panel>
        <Findings run={run} />
      </div>
      <div className="min-w-0 space-y-6">
        <Panel title="What was checked">
          {!!run.limitations?.length && <Notice tone="warn" className="mb-3"><ul className="list-disc space-y-1 pl-4">{run.limitations.map((line) => <li key={line}>{line}</li>)}</ul></Notice>}
          <ul className="divide-y divide-[var(--border-subtle)] text-sm">
            {(run.coverage_map ?? []).map((item) => {
              const status = CHECK_STATUS[item.status] ?? { label: words(item.status), tone: "neutral" as const };
              return (
                <li key={item.engine} className="py-2.5">
                  <span className="flex items-center justify-between gap-2">{engineName(item.engine)}<Badge tone={status.tone}>{status.label}</Badge></span>
                  {item.reason && <span className="mt-1 block text-xs text-[var(--text-muted)]">{item.reason}</span>}
                </li>
              );
            })}
          </ul>
          {!run.coverage_map?.length && <p className="text-sm text-[var(--text-secondary)]">Nothing is recorded.</p>}
        </Panel>
        <Exports runId={run.id} />
        <Volunteers runId={run.id} />
      </div>
    </div>
  );
}
