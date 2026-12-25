"use client";

import React, { useEffect, useState } from "react";
import { useParams } from "next/navigation";
import { AppShell } from "@/components/AppShell";
import { Badge, Button, ButtonLink, Check, Empty, Field, Notice, Outcome, Panel, Ready } from "@/components/ui";
import { post } from "@/lib/api";
import { plural, words } from "@/lib/format";
import { useAction, useResource } from "@/lib/hooks";
import { useSession } from "@/lib/session";

interface Step {
  step_index: number;
  url: string;
  action_type: string;
  locator_bundle?: { role?: string; name?: string };
  policy_decision?: { allowed?: boolean; reason?: string };
  think_aloud: string | null;
  frustration_after: number;
  page_latency_ms: number;
  screenshot_sha256: string | null;
  som_screenshot_sha256: string | null;
}

interface SessionDetail {
  interview_available?: boolean;
  session: { status: string; outcome: string | null; outcome_verified: boolean; abandonment_cause: string | null; trace_artifact_sha256: string | null; har_artifact_sha256: string | null; video_artifact_sha256: string | null };
  persona: { name: string; narrative: { background?: string } };
  steps: Step[];
}

interface Interview {
  remaining: number;
  messages: Array<{ id: string; question: string; status: "pending" | "answered" | "failed"; answer: { answer: string; cited_step_indices: number[] } | null }>;
}

export default function PersonaPage() {
  const { id, sessionId } = useParams<{ id: string; sessionId: string }>();
  return <Persona key={sessionId} runId={id} sessionId={sessionId} />;
}

function Ask({ base, show }: { base: string; show: (step: number) => void }) {
  const { can } = useSession();
  const interview = useResource<Interview>(`${base}/interview`);
  const [question, setQuestion] = useState("");
  const action = useAction();
  const { reload } = interview;
  const waiting = interview.data?.messages.some((message) => message.status === "pending");
  useEffect(() => {
    if (!waiting) return;
    const timer = setInterval(() => void reload(), 2500);
    return () => clearInterval(timer);
  }, [waiting, reload]);
  const send = (event: React.FormEvent) => {
    event.preventDefault();
    void action.run("ask", async () => { await post(`${base}/interview`, { question: question.trim() }); setQuestion(""); await reload(); });
  };
  return (
    <Panel title="Ask this persona" description="A language model answers from the recorded steps only. Treat it as an explanation, not as proof.">
      <Ready of={interview} rows={1}>
        {(data) => (
          <>
            <ul className="space-y-4">
              {data.messages.map((message) => (
                <li key={message.id} className="text-sm">
                  <p className="font-medium">{message.question}</p>
                  {message.status === "answered" && message.answer ? (
                    <>
                      <p className="mt-1 text-[var(--text-secondary)]">{message.answer.answer}</p>
                      <p className="mt-1 flex flex-wrap gap-2 text-xs">{message.answer.cited_step_indices.map((step) => <button key={step} type="button" className="link" onClick={() => show(step)}>Step {step}</button>)}</p>
                    </>
                  ) : <p className="mt-1 text-[var(--text-muted)]">{message.status === "pending" ? "Waiting for the answer…" : "No answer could be made. This question does not count."}</p>}
                </li>
              ))}
            </ul>
            {can("persona.interview") && (
              <form onSubmit={send} className="mt-4 space-y-3">
                <Field label="Question" hint={`${plural(data.remaining, "question")} left for this run`}><textarea required rows={2} minLength={3} maxLength={500} value={question} onChange={(event) => setQuestion(event.target.value)} placeholder="Why did you go back to the first page?" /></Field>
                <Button type="submit" disabled={!data.remaining || !question.trim()} busy={!!action.busy}>Ask</Button>
              </form>
            )}
          </>
        )}
      </Ready>
      <Outcome of={action} />
    </Panel>
  );
}

function Persona({ runId, sessionId }: { runId: string; sessionId: string }) {
  const base = `/api/runs/${runId}/agents/${sessionId}`;
  const detail = useResource<SessionDetail>(base);
  const [position, setPosition] = useState(0);
  const [marks, setMarks] = useState(false);
  return (
    <AppShell title={detail.data?.persona.name || "Persona"} actions={<ButtonLink href={`/runs/${runId}/journeys`}>All personas</ButtonLink>}>
      <Ready of={detail}>
        {({ session, persona, steps, interview_available: open }) => {
          const step = steps[position];
          const image = marks ? step?.som_screenshot_sha256 ?? step?.screenshot_sha256 : step?.screenshot_sha256;
          const files = [["trace.zip", session.trace_artifact_sha256], ["network.har", session.har_artifact_sha256], ["video.webm", session.video_artifact_sha256]].filter((file): file is [string, string] => !!file[1]);
          return (
            <div className="grid gap-6 lg:grid-cols-[minmax(0,2fr)_minmax(0,1fr)]">
              <div className="min-w-0 space-y-6">
                <Panel title={session.outcome_verified ? "Reached the goal" : words(session.status)} description={persona.narrative?.background}>
                  {(session.abandonment_cause || session.outcome) && <p className="text-sm">{session.abandonment_cause || session.outcome}</p>}
                  {!!files.length && <p className="mt-3 flex flex-wrap gap-3 text-sm">{files.map(([name, digest]) => <a key={name} className="link" href={`/api/runs/${runId}/artifacts/${digest}`} download={name}>{name}</a>)}</p>}
                </Panel>
                <Panel title={step ? `Step ${step.step_index}: ${words(step.action_type)}` : "Steps"} description={step && <span className="break-all">{step.url}</span>}
                  actions={steps.length > 1 && <><Button disabled={!position} onClick={() => setPosition(position - 1)}>Previous</Button><Button disabled={position >= steps.length - 1} onClick={() => setPosition(position + 1)}>Next</Button></>}>
                  {!step ? <Empty title="This persona took no step" /> : (
                    <div className="space-y-3">
                      {step.think_aloud && <blockquote className="border-l-2 border-[var(--accent)] pl-3 text-sm">{step.think_aloud}</blockquote>}
                      {step.locator_bundle?.name && <p className="text-sm text-[var(--text-secondary)]">On: {step.locator_bundle.role} “{step.locator_bundle.name}”</p>}
                      {step.policy_decision?.allowed === false && <Notice tone="warn">CrowdLens refused this action: {step.policy_decision.reason ?? "it was not allowed"}. This is not a fault of the site.</Notice>}
                      {image ? (
                         
                        <img src={`/api/runs/${runId}/artifacts/${image}`} alt={`The page at step ${step.step_index}`} className="max-h-[36rem] w-full rounded-md bg-[var(--bg-canvas)] object-contain" />
                      ) : null}
                      {step.som_screenshot_sha256 && <Check label="Show the controls as the persona saw them" checked={marks} onChange={(event) => setMarks(event.target.checked)} />}
                    </div>
                  )}
                </Panel>
              </div>
              <div className="min-w-0 space-y-6">
                <Panel title="All steps" description={image ? undefined : "Steps are kept in words. A picture of a whole page could show personal data, so none is stored."}>
                  <ol className="max-h-[32rem] space-y-1 overflow-y-auto">
                    {steps.map((item, index) => (
                      <li key={item.step_index}>
                        <button type="button" aria-current={index === position ? "step" : undefined} onClick={() => setPosition(index)}
                          className={`flex w-full items-center justify-between gap-2 rounded-md px-2 py-1.5 text-left text-sm ${index === position ? "bg-[var(--bg-elevated)] font-medium" : "hover:bg-[var(--bg-elevated)]"}`}>
                          <span className="truncate">{item.step_index}. {words(item.action_type)}{item.locator_bundle?.name && ` “${item.locator_bundle.name}”`}</span>
                          {item.frustration_after >= 0.6 && <Badge tone="warn">Frustrated</Badge>}
                        </button>
                      </li>
                    ))}
                  </ol>
                </Panel>
                {open ? <Ask base={base} show={(number) => setPosition(Math.max(0, steps.findIndex((item) => item.step_index === number)))} />
                  : <Panel title="Ask this persona"><p className="text-sm text-[var(--text-secondary)]">You can ask questions when the run has completed.</p></Panel>}
              </div>
            </div>
          );
        }}
      </Ready>
    </AppShell>
  );
}
