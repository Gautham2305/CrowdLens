"use client";

import React, { useState } from "react";
import { useRouter } from "next/navigation";
import { AppShell } from "@/components/AppShell";
import { Team } from "@/components/Team";
import { Button, Check, Confirm, Field, Notice, Outcome, Panel } from "@/components/ui";
import { apiFetch, post } from "@/lib/api";
import { useAction } from "@/lib/hooks";
import { type AuthMe, forgetSession, refreshSession, useSession } from "@/lib/session";

function Evidence({ me, editable }: { me: AuthMe; editable: boolean }) {
  const [days, setDays] = useState(me.organization.retention_days);
  const action = useAction();
  const save = (event: React.FormEvent) => {
    event.preventDefault();
    void action.run("save", async () => {
      await apiFetch("/api/settings/organization", { method: "PATCH", body: JSON.stringify({ retention_days: days }) });
      await refreshSession();
      return `Saved. Evidence is deleted ${days} days after its run ends.`;
    });
  };
  return (
    <Panel title="How long evidence is kept"
      description="After this time, pictures, recorded steps, findings and PDF files of a run are deleted for good. The run's date, status and credit use stay.">
      <form onSubmit={save} className="flex flex-wrap items-end gap-3">
        <Field label="Days, from 7 to 365" className="w-44">
          <input type="number" required min={7} max={365} disabled={!editable} value={Number.isNaN(days) ? "" : days} onChange={(event) => setDays(event.target.valueAsNumber)} />
        </Field>
        {editable && <Button type="submit" variant="primary" busy={!!action.busy}>Save</Button>}
      </form>
      {days < me.organization.retention_days && <Notice tone="warn" className="mt-3">A shorter time also applies to runs that you already have.</Notice>}
      <Outcome of={action} />
    </Panel>
  );
}

function ModelProcessing({ me, editable }: { me: AuthMe; editable: boolean }) {
  const on = me.organization.model_processing !== false;
  const action = useAction();
  const change = (next: boolean) => action.run("change", async () => {
    await apiFetch("/api/settings/organization", { method: "PATCH", body: JSON.stringify({ model_processing: next }) });
    await refreshSession();
    return next ? "Model processing is on." : "Model processing is off. Runs under way stop before their next model request.";
  });
  return (
    <Panel title="Model processing"
      description="Personas need a language model from Anthropic. It receives page text, addresses and, for difficult steps, a drawing of the layout with small pieces of the page. Email addresses, card numbers and values from forms are removed first.">
      <Check checked={on} disabled={!editable || !!action.busy} onChange={(event) => change(event.target.checked)} label="Send page content to the language model"
        hint="Without it no new run with personas can start. Earlier reports stay readable." />
      <Outcome of={action} />
    </Panel>
  );
}

function EvidencePictures({ me, editable }: { me: AuthMe; editable: boolean }) {
  const on = me.organization.evidence_pictures === true;
  const action = useAction();
  const change = (next: boolean) => action.run("change", async () => {
    await apiFetch("/api/settings/organization", { method: "PATCH", body: JSON.stringify({ evidence_pictures: next }) });
    await refreshSession();
    return next ? "New runs keep pictures." : "New runs keep no pictures. Earlier pictures stay until their time ends.";
  });
  return (
    <Panel title="Pictures of defects"
      description="A small picture of the element makes a confirmed defect easier to understand. It is taken in a browser that is not signed in. Form values, email addresses, card numbers and embedded pages are painted over. Names in ordinary text and text inside images stay visible.">
      <Check checked={on} disabled={!editable || !!action.busy} onChange={(event) => change(event.target.checked)} label="Keep pictures of confirmed defects"
        hint="Pictures are deleted together with the other evidence of a run." />
      <Outcome of={action} />
    </Panel>
  );
}

function CloseWorkspace({ me }: { me: AuthMe }) {
  const router = useRouter();
  const [name, setName] = useState("");
  const [receipt, setReceipt] = useState<number | null>(null);
  const action = useAction();
  const close = () => action.run("close", async () => {
    const result = await apiFetch<{ financial_records_kept_days: number }>("/api/auth/account",
      { method: "DELETE", body: JSON.stringify({ confirm_name: name }) });
    setReceipt(result.financial_records_kept_days);
  });
  if (receipt !== null) {
    return (
      <Panel title="Your workspace is closing">
        <p className="text-sm text-[var(--text-secondary)]">
          You are signed out. Subscriptions are being cancelled, runs are stopping, and projects, evidence and accounts are being erased.
          Payment records stay for {receipt} days without your name, because the law can ask for them.
        </p>
        <Button className="mt-4" onClick={() => { forgetSession(); router.push("/"); }}>Leave</Button>
      </Panel>
    );
  }
  return (
    <Panel tone="danger" title="Close this workspace"
      description="Everything in it is erased: projects, runs, reports, test accounts and unused credits. Subscriptions are cancelled. This cannot be undone.">
      <div className="flex flex-wrap items-end gap-3">
        <Field label={`Type “${me.organization.name}” to confirm`} className="min-w-64 flex-1">
          <input value={name} autoComplete="off" onChange={(event) => setName(event.target.value)} />
        </Field>
        <Confirm trigger="Close workspace" triggerVariant="danger" title={`Close ${me.organization.name}?`} confirm="Erase everything"
          disabled={name.trim() !== me.organization.name.trim()} busy={!!action.busy} onConfirm={close}>
          All data of this workspace will be erased, for every member. You must have signed in within the last 15 minutes.
        </Confirm>
      </div>
      <Outcome of={action} />
    </Panel>
  );
}

function Sessions() {
  const router = useRouter();
  const action = useAction();
  const everywhere = () => action.run("out", async () => {
    await post("/api/auth/logout?all_devices=true");
    forgetSession();
    router.push("/login");
  });
  return (
    <Panel title="Your sessions" description="Use this when you signed in on a device that you no longer have.">
      <Button busy={!!action.busy} onClick={everywhere}>Sign out on every device</Button>
      <Outcome of={action} />
    </Panel>
  );
}

export default function SettingsPage() {
  const { me, can } = useSession();
  const owner = can("workspace.settings");
  return (
    <AppShell title="Workspace settings">
      {me && (
        <div className="max-w-3xl space-y-6">
          {!owner && <Notice>Only the owner of {me.organization.name} can change these settings.</Notice>}
          <Team key={me.organization.id} me={me} can={can} />
          <Evidence me={me} editable={owner} />
          <ModelProcessing me={me} editable={owner} />
          <EvidencePictures me={me} editable={owner} />
          <Sessions />
          {can("workspace.delete") && <CloseWorkspace me={me} />}
        </div>
      )}
    </AppShell>
  );
}
