"use client";

import React, { useEffect, useRef, useState } from "react";
import { useParams } from "next/navigation";
import { BrandMark } from "@/components/BrandMark";
import { Button, Field, Outcome, Panel, Ready } from "@/components/ui";
import { post } from "@/lib/api";
import { useAction, useResource } from "@/lib/hooks";

/** A volunteer opens this from a link, without an account. */
export default function CompanionPage() {
  const { token } = useParams<{ token: string }>();
  const task = useResource<{ task_title: string; task_instructions: string }>(`/api/public/companion/${encodeURIComponent(token)}`);
  const [form, setForm] = useState({ participant_label: "", completed: "", minutes: 1, stuck_step_url: "", notes: "" });
  const [sent, setSent] = useState(false);
  const action = useAction();
  const done = useRef<HTMLHeadingElement>(null);
  useEffect(() => { if (sent) done.current?.focus(); }, [sent]);
  const set = (key: keyof typeof form) => (event: React.ChangeEvent<HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement>) => setForm({ ...form, [key]: event.target.value });

  const submit = (event: React.FormEvent) => {
    event.preventDefault();
    void action.run("send", async () => {
      await post(`/api/public/companion/${encodeURIComponent(token)}/submit`, {
        participant_label: form.participant_label.trim(), completed: form.completed === "yes",
        duration_seconds: Math.max(1, Math.round(Number(form.minutes) * 60)), stuck_step_url: form.stuck_step_url.trim() || null, notes: form.notes.trim(),
      });
      setSent(true);
    });
  };

  return (
    <div className="min-h-screen bg-[var(--bg-canvas)] text-[var(--text-primary)]">
      <header className="border-b border-[var(--border-subtle)] bg-[var(--bg-surface)] px-4 py-4"><div className="mx-auto max-w-2xl"><BrandMark /></div></header>
      <main className="mx-auto max-w-2xl px-4 py-10">
        {sent ? (
          <Panel><h1 ref={done} tabIndex={-1} className="text-lg font-semibold">Thank you</h1><p className="mt-2 text-sm text-[var(--text-secondary)]">Your answer has been saved. You can close this page.</p></Panel>
        ) : (
          <Ready of={task} rows={2}>
            {(data) => (
              <Panel>
                <h1 className="text-lg font-semibold">{data.task_title}</h1>
                <p className="mt-2 whitespace-pre-line text-sm">{data.task_instructions}</p>
                <form onSubmit={submit} className="mt-6 space-y-4 border-t border-[var(--border-subtle)] pt-6">
                  <Field label="Who are you?" hint="A role is enough, for example “new customer”. You do not have to give your name."><input required maxLength={80} value={form.participant_label} onChange={set("participant_label")} /></Field>
                  <Field label="Did you finish the task?"><select required value={form.completed} onChange={set("completed")}><option value="" disabled>Choose</option><option value="yes">Yes</option><option value="no">No, I got stuck or gave up</option></select></Field>
                  <Field label="About how many minutes did it take?"><input type="number" required min={0.5} max={60} step={0.5} value={form.minutes} onChange={set("minutes")} /></Field>
                  <Field label="Where did you hesitate? (optional)" hint="Copy the address of the page."><input type="url" maxLength={2048} value={form.stuck_step_url} onChange={set("stuck_step_url")} placeholder="https://" /></Field>
                  <Field label="What was unclear? (optional)" hint="Please leave out passwords and personal data."><textarea rows={4} maxLength={1000} value={form.notes} onChange={set("notes")} /></Field>
                  <p className="hint">Your answer goes to the team that sent you this link. It is deleted together with their test results.</p>
                  <Button type="submit" variant="primary" busy={!!action.busy}>Send answer</Button>
                  <Outcome of={action} />
                </form>
              </Panel>
            )}
          </Ready>
        )}
      </main>
    </div>
  );
}
