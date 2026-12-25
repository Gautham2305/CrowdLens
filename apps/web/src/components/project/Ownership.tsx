"use client";

import React, { useState } from "react";
import { Badge, Button, Check, Confirm, Field, Notice, Outcome, Panel } from "@/components/ui";
import { apiFetch, post } from "@/lib/api";
import { when } from "@/lib/format";
import { useAction } from "@/lib/hooks";
import type { Authority, Challenge, EnvironmentInfo } from "@/lib/project";
import { useSession } from "@/lib/session";

function Copy({ label, value }: { label: string; value: string }) {
  const [copied, setCopied] = useState(false);
  return (
    <div>
      <dt className="text-xs text-[var(--text-secondary)]">{label}</dt>
      <dd className="mt-1 flex items-start gap-2">
        <code className="min-w-0 flex-1 break-all rounded-md bg-[var(--bg-canvas)] px-2 py-1.5 text-xs">{value}</code>
        <Button aria-label={`Copy ${label.toLowerCase()}`} onClick={() => navigator.clipboard.writeText(value).then(() => setCopied(true), () => setCopied(false))}>
          {copied ? "Copied" : "Copy"}
        </Button>
      </dd>
    </div>
  );
}

/** Step one: everything beyond the entry page depends on a current proof that this site is the customer's. */
export function Ownership({ env, authority, changed }: { env: EnvironmentInfo; authority: Authority | null; changed: () => Promise<void> }) {
  const { can } = useSession();
  const [method, setMethod] = useState<"well_known" | "dns_txt">("well_known");
  const [fresh, setFresh] = useState<Challenge | null>(null);
  const action = useAction();
  const challenge = fresh ?? authority?.pending ?? null;
  const base = `/api/environments/${env.id}`;

  const start = () => action.run("start", async () => { setFresh(await post<Challenge>(`${base}/verify/init`, { method })); });
  const check = () => action.run("check", async () => {
    const result = await post<{ verified: boolean; detail: string }>(`${base}/verify/check?verification_id=${challenge!.verification_id}`);
    if (!result.verified) throw new Error(`Not found yet. ${result.detail}`);
    setFresh(null);
    await changed();
    return "Ownership is proved. You can now choose what CrowdLens may read.";
  });
  const revoke = () => action.run("revoke", async () => {
    await apiFetch(`${base}/verification`, { method: "DELETE" });
    setFresh(null);
    await changed();
    return "The proof, the sandbox statement and every load permission are withdrawn.";
  });

  return (
    <Panel title="1. Prove that this site is yours"
      description="Until then CrowdLens reads the first page only. A proof lasts 30 days."
      actions={<Badge tone={env.is_verified ? "good" : "warn"}>{env.is_verified ? "Verified" : "Not verified"}</Badge>}>
      {env.is_verified ? (
        <div className="flex flex-wrap items-center justify-between gap-3">
          <p className="text-sm text-[var(--text-secondary)]">
            <span className="font-mono text-[var(--text-primary)]">{env.origin_host}</span> is verified{authority?.verified_until && ` until ${when(authority.verified_until)}`}.
          </p>
          {can("environment.verify") && (
            <Confirm trigger="Withdraw proof" title="Withdraw the proof of ownership?" confirm="Withdraw" busy={action.busy === "revoke"} onConfirm={revoke}>
              The environment goes back to reading its first page only. The sandbox statement and load permissions end now, including for tests that are running.
            </Confirm>
          )}
        </div>
      ) : !can("environment.verify") ? (
        <p className="text-sm text-[var(--text-secondary)]">An administrator or the owner of this workspace can prove ownership.</p>
      ) : (
        <div className="space-y-4">
          <fieldset>
            <legend className="label">How do you want to prove it?</legend>
            <div className="flex flex-wrap gap-4 text-sm">
              {([["well_known", "Put a file on the site"], ["dns_txt", "Add a DNS record"]] as const).map(([value, name]) => (
                <label key={value} className="inline-flex items-center gap-2">
                  <input type="radio" name={`method-${env.id}`} checked={method === value} onChange={() => setMethod(value)} className="accent-[var(--accent)]" />{name}
                </label>
              ))}
            </div>
          </fieldset>
          <Button variant={challenge ? "secondary" : "primary"} busy={action.busy === "start"} onClick={start}>
            {challenge ? "Get a new code" : "Get the code"}
          </Button>
          {challenge && (
            <div className="obs-subpanel space-y-3 p-4">
              <dl className="space-y-3">
                <Copy label={challenge.method === "dns_txt" ? "Name of the TXT record" : "Address of the file"} value={challenge.place} />
                <Copy label={challenge.method === "dns_txt" ? "Value of the record" : "Content of the file"} value={challenge.token} />
              </dl>
              <p className="hint">The code works for 24 hours. A new DNS record can take a while to spread, and you can check as often as you like.</p>
              <Button variant="primary" busy={action.busy === "check"} onClick={check}>{action.busy === "check" ? "Checking…" : "Check now"}</Button>
              {!action.error && challenge.last_error && <Notice tone="warn">Last check: {challenge.last_error}</Notice>}
            </div>
          )}
        </div>
      )}
      <Outcome of={action} />
    </Panel>
  );
}

const STATEMENT = "I confirm that this environment is a non-production copy, and that CrowdLens may submit forms and change its data.";

/** Step three: only a copy without real customers may be changed. */
export function Sandbox({ env, changed }: { env: EnvironmentInfo; changed: () => Promise<void> }) {
  const { can } = useSession();
  const [sure, setSure] = useState(false);
  const action = useAction();
  const attest = () => action.run("attest", async () => {
    await post(`/api/environments/${env.id}/sandbox-attest`, { confirmed_non_production: true, attestation_statement: STATEMENT });
    setSure(false);
    await changed();
    return "Recorded. Personas can now complete whole tasks on this copy.";
  });
  return (
    <Panel title="3. Allow changes on a test copy (optional)"
      description="On a sandbox, personas may submit forms, sign in and walk through a test checkout. Never do this for a site that real people use."
      actions={<Badge tone={env.is_sandbox_attested ? "good" : "neutral"}>{env.is_sandbox_attested ? "Sandbox" : "Read only"}</Badge>}>
      {env.is_sandbox_attested ? (
        <p className="text-sm text-[var(--text-secondary)]">The owner stated that this is a non-production copy. Withdraw the proof of ownership to end this.</p>
      ) : !can("environment.attest") ? (
        <p className="text-sm text-[var(--text-secondary)]">Only the owner of this workspace can make this statement.</p>
      ) : (
        <div className="space-y-3">
          <Check checked={sure} disabled={!env.is_verified} onChange={(event) => setSure(event.target.checked)} label={STATEMENT}
            hint={env.is_verified ? "The statement is stored with your name in the audit record." : "Prove ownership first."} />
          <Button disabled={!sure || !env.is_verified} busy={!!action.busy} onClick={attest}>Record the statement</Button>
        </div>
      )}
      <Outcome of={action} />
    </Panel>
  );
}

/** Step four: load can hurt a site, so it needs a named person, a limit and an end time. */
export function LoadPermission({ env, authority, changed }: { env: EnvironmentInfo; authority: Authority | null; changed: () => Promise<void> }) {
  const { can, me } = useSession();
  const [form, setForm] = useState({ owner_name: "", max_vus: 30, max_duration_seconds: 120, window_hours: 4 });
  const action = useAction();
  const number = (key: "max_vus" | "max_duration_seconds" | "window_hours") => (event: React.ChangeEvent<HTMLInputElement>) =>
    setForm({ ...form, [key]: event.target.valueAsNumber });
  const allow = (event: React.FormEvent) => {
    event.preventDefault();
    void action.run("allow", async () => {
      const grant = await post<{ window_end: string }>(`/api/environments/${env.id}/load-authorizations`,
        { ...form, owner_name: form.owner_name.trim() || me?.user.name });
      await changed();
      return `Load tests are allowed until ${when(grant.window_end)}.`;
    });
  };
  const revoke = (id: string) => action.run(id, async () => {
    await apiFetch(`/api/environments/${env.id}/load-authorizations/${id}`, { method: "DELETE" });
    await changed();
    return "Permission withdrawn. A test that was running has stopped.";
  });
  return (
    <Panel title="4. Allow load tests (optional)" description="A load test sends many visitors at once. You set the limit and the end time, and you can stop it at any moment.">
      {!!authority?.load_authorizations.length && (
        <ul className="mb-4 space-y-2">
          {authority.load_authorizations.map((grant) => (
            <li key={grant.id} className="obs-subpanel flex flex-wrap items-center justify-between gap-2 p-3 text-sm">
              <span>Up to {grant.max_vus} visitors for {grant.max_duration_seconds} s, until {when(grant.window_end)}. Allowed by {grant.owner_name}.</span>
              {can("load.dispatch") && <Button variant="danger" busy={action.busy === grant.id} onClick={() => revoke(grant.id)}>Withdraw</Button>}
            </li>
          ))}
        </ul>
      )}
      {!can("load.authorize") ? (
        <p className="text-sm text-[var(--text-secondary)]">Only the owner of this workspace can allow load tests.</p>
      ) : !env.is_sandbox_attested ? (
        <p className="text-sm text-[var(--text-secondary)]">Load tests need the sandbox statement from step 3.</p>
      ) : (
        <form onSubmit={allow} className="grid gap-3 sm:grid-cols-2">
          <Field label="Who allows this?"><input required minLength={2} value={form.owner_name} placeholder={me?.user.name} onChange={(event) => setForm({ ...form, owner_name: event.target.value })} /></Field>
          <Field label="Most visitors at once"><input type="number" required min={1} max={500} value={form.max_vus} onChange={number("max_vus")} /></Field>
          <Field label="Longest test, in seconds"><input type="number" required min={10} max={600} value={form.max_duration_seconds} onChange={number("max_duration_seconds")} /></Field>
          <Field label="Allowed for, in hours"><input type="number" required min={1} max={24} value={form.window_hours} onChange={number("window_hours")} /></Field>
          <div className="sm:col-span-2"><Button type="submit" busy={action.busy === "allow"}>Allow load tests</Button></div>
        </form>
      )}
      <Outcome of={action} />
    </Panel>
  );
}
