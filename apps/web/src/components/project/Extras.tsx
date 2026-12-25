"use client";

import React, { useState } from "react";
import { Badge, Button, Confirm, Empty, Field, Notice, Outcome, Panel, Ready, TableScroll } from "@/components/ui";
import { apiFetch, post } from "@/lib/api";
import { plural, when, words } from "@/lib/format";
import { useAction, useResource } from "@/lib/hooks";
import type { EnvironmentInfo, ProjectDetail } from "@/lib/project";
import { useSession } from "@/lib/session";

export function Credentials({ env }: { env: EnvironmentInfo }) {
  const { can } = useSession();
  const list = useResource<Array<{ id: string; alias: string; login_url?: string | null; created_at: string }>>(
    env.is_verified ? `/api/environments/${env.id}/credentials` : null);
  const [form, setForm] = useState({ alias: "", login_url: "", username: "", password: "" });
  const action = useAction();
  const set = (key: keyof typeof form) => (event: React.ChangeEvent<HTMLInputElement>) => setForm({ ...form, [key]: event.target.value });
  const save = (event: React.FormEvent) => {
    event.preventDefault();
    void action.run("save", async () => {
      await post(`/api/environments/${env.id}/credentials`, { ...form, login_url: form.login_url || null });
      setForm({ alias: "", login_url: "", username: "", password: "" });
      await list.reload();
      return "Saved. The password is encrypted, and nobody can read it back.";
    });
  };
  const remove = (id: string) => action.run(id, async () => {
    await apiFetch(`/api/environments/${env.id}/credentials/${id}`, { method: "DELETE" });
    await list.reload();
    return "Deleted.";
  });
  return (
    <Panel title="Test accounts" description="CrowdLens signs in once when a run starts, and every persona then sees your site as this account. Use an account made for testing.">
      {!env.is_verified ? <p className="text-sm text-[var(--text-secondary)]">Prove ownership before you store an account.</p> : (
        <>
          <Ready of={list} rows={1}>
            {(rows) => !rows.length ? <p className="text-sm text-[var(--text-secondary)]">No test account stored. Runs see your site as a visitor without an account.</p> : (
              <ul className="space-y-2">
                {rows.map((row) => (
                  <li key={row.id} className="obs-subpanel flex items-center justify-between gap-2 p-3 text-sm">
                    <span className="min-w-0 truncate">{row.alias}{row.id === rows[0].id && rows.length > 1 && <span className="ml-2"><Badge tone="good">Used by runs</Badge></span>}<span className="block text-xs text-[var(--text-muted)]">Added {when(row.created_at)}</span></span>
                    {can("credential.manage") && (
                      <Confirm trigger="Delete" label={`Delete ${row.alias}`} title={`Delete ${row.alias}?`} confirm="Delete" busy={action.busy === row.id} onConfirm={() => remove(row.id)}>
                        {rows.length > 1 ? "Runs then sign in with the newest account that is left." : "Runs then see your site as a visitor without an account."}
                      </Confirm>
                    )}
                  </li>
                ))}
              </ul>
            )}
          </Ready>
          {can("credential.manage") && (
            <form onSubmit={save} autoComplete="off" className="mt-4 space-y-3 border-t border-[var(--border-subtle)] pt-4">
              <Field label="Name"><input required maxLength={64} value={form.alias} onChange={set("alias")} placeholder="Staging customer" /></Field>
              <Field label="Address of the sign-in page (if empty, the entry page)"><input type="url" value={form.login_url} onChange={set("login_url")} /></Field>
              <Field label="User name or email"><input required autoComplete="off" value={form.username} onChange={set("username")} /></Field>
              <Field label="Password"><input required minLength={6} type="password" autoComplete="new-password" value={form.password} onChange={set("password")} /></Field>
              <p className="text-xs text-[var(--text-muted)]">
                The sign-in form is the only form that a read-only run sends. No AI model receives the password, and it is removed from evidence. The page must be on the same host as this environment.
                Single sign-on, one-time codes and robot checks are not supported. If the sign-in fails, the run stops before any persona starts and costs nothing. Defect pictures are not taken in signed-in runs.
              </p>
              <Button type="submit" busy={action.busy === "save"}>Store account</Button>
            </form>
          )}
        </>
      )}
      <Outcome of={action} />
    </Panel>
  );
}

const RHYTHM: Record<string, string> = { "@hourly": "Every hour", "@daily": "Every day", "@weekly": "Every week" };

export function Schedules({ project, env }: { project: ProjectDetail; env: EnvironmentInfo }) {
  const { can } = useSession();
  const list = useResource<Array<{ id: string; environment_id: string; cron_expr: string; agent_count: number; enabled: boolean; next_run_at: string }>>(
    `/api/projects/${project.id}/schedules`);
  const [rhythm, setRhythm] = useState("@daily");
  const [cron, setCron] = useState("0 6 * * 1-5");
  const [seats, setSeats] = useState(10);
  const action = useAction();
  const add = (event: React.FormEvent) => {
    event.preventDefault();
    void action.run("add", async () => {
      const row = await post<{ next_run_at: string }>(`/api/projects/${project.id}/schedules`,
        { environment_id: env.id, cron_expr: rhythm === "custom" ? cron : rhythm, agent_count: seats });
      await list.reload();
      return `Scheduled. The next run starts ${when(row.next_run_at)}.`;
    });
  };
  const stop = (id: string) => action.run(id, async () => {
    await apiFetch(`/api/projects/${project.id}/schedules/${id}`, { method: "DELETE" });
    await list.reload();
    return "Schedule stopped.";
  });
  return (
    <Panel title="Scheduled runs" description="Each run uses one credit per persona, like a run that you start yourself.">
      <Ready of={list} rows={1}>
        {(rows) => {
          const live = rows.filter((row) => row.enabled);
          return !live.length ? <p className="text-sm text-[var(--text-secondary)]">Nothing is scheduled.</p> : (
            <ul className="space-y-2">
              {live.map((row) => (
                <li key={row.id} className="obs-subpanel flex items-center justify-between gap-2 p-3 text-sm">
                  <span>
                    {RHYTHM[row.cron_expr] ?? <code>{row.cron_expr}</code>}, {plural(row.agent_count, "persona")} on {project.environments.find((item) => item.id === row.environment_id)?.name ?? "a removed environment"}
                    <span className="block text-xs text-[var(--text-muted)]">Next: {when(row.next_run_at)}</span>
                  </span>
                  {can("schedule.manage") && <Button variant="danger" busy={action.busy === row.id} onClick={() => stop(row.id)} aria-label={`Stop schedule ${row.cron_expr}`}>Stop</Button>}
                </li>
              ))}
            </ul>
          );
        }}
      </Ready>
      {can("schedule.manage") && (
        <form onSubmit={add} className="mt-4 grid gap-3 border-t border-[var(--border-subtle)] pt-4 sm:grid-cols-2">
          <Field label="How often">
            <select value={rhythm} onChange={(event) => setRhythm(event.target.value)}>
              {Object.entries(RHYTHM).map(([value, name]) => <option key={value} value={value}>{name}</option>)}
              <option value="custom">Other times</option>
            </select>
          </Field>
          <Field label="Personas"><input type="number" required min={1} max={20} value={seats} onChange={(event) => setSeats(event.target.valueAsNumber)} /></Field>
          {rhythm === "custom" && (
            <Field className="sm:col-span-2" label="Times in cron format" hint="Five fields, in UTC. For example 0 6 * * 1-5 is 06:00 on working days.">
              <input required value={cron} onChange={(event) => setCron(event.target.value)} className="font-mono" />
            </Field>
          )}
          <div className="sm:col-span-2"><Button type="submit" busy={action.busy === "add"}>Schedule for {env.name}</Button></div>
        </form>
      )}
      <Outcome of={action} />
    </Panel>
  );
}

const EVENTS = { "run.completed": "A run ends", "regression.detected": "A run finds a problem that the last one did not have" };

function Deliveries({ url }: { url: string }) {
  const list = useResource<Array<{ id: string; event: string; status: string; attempts: number; response_status: number | null; last_error: string | null; created_at: string }>>(url);
  return (
    <Ready of={list} rows={1}>
      {(rows) => !rows.length ? <p className="p-3 text-sm text-[var(--text-secondary)]">Nothing sent yet.</p> : (
        <TableScroll label="Deliveries">
          <table className="table">
            <thead><tr><th scope="col">Event</th><th scope="col">Time</th><th scope="col">Result</th><th scope="col">Tries</th></tr></thead>
            <tbody>
              {rows.map((row) => (
                <tr key={row.id}>
                  <td>{row.event}</td><td className="whitespace-nowrap">{when(row.created_at)}</td>
                  <td>{words(row.status)}{row.response_status ? ` (HTTP ${row.response_status})` : ""}{row.last_error && <span className="block text-xs text-[var(--text-muted)]">{row.last_error}</span>}</td>
                  <td>{row.attempts}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </TableScroll>
      )}
    </Ready>
  );
}

export function Webhooks({ projectId }: { projectId: string }) {
  const { can } = useSession();
  const base = `/api/projects/${projectId}/webhooks`;
  const list = useResource<Array<{ id: string; url: string; events: string[]; enabled: boolean }>>(can("webhook.manage") ? base : null);
  const [url, setUrl] = useState("");
  const [events, setEvents] = useState<string[]>(Object.keys(EVENTS));
  const [secret, setSecret] = useState<string | null>(null);
  const [open, setOpen] = useState<string | null>(null);
  const action = useAction();
  if (!can("webhook.manage")) return null;

  const add = (event: React.FormEvent) => {
    event.preventDefault();
    void action.run("add", async () => {
      setSecret((await post<{ signing_secret: string }>(base, { url, events })).signing_secret);
      setUrl("");
      await list.reload();
    });
  };
  const rotate = (id: string) => action.run(`rotate-${id}`, async () => {
    setSecret((await post<{ signing_secret: string }>(`${base}/${id}/rotate`)).signing_secret);
  });
  const remove = (id: string) => action.run(id, async () => {
    await apiFetch(`${base}/${id}`, { method: "DELETE" });
    await list.reload();
    return "Removed. Nothing more is sent there.";
  });

  return (
    <Panel title="Webhooks" description="CrowdLens can tell your own system when something happens.">
      {secret && (
        <Notice tone="warn" className="mb-4">
          <p>Copy the signing secret now. It is shown only once.</p>
          <code className="my-2 block break-all text-xs">{secret}</code>
          <Button onClick={() => setSecret(null)}>I have copied it</Button>
        </Notice>
      )}
      <Ready of={list} rows={1}>
        {(rows) => {
          const live = rows.filter((row) => row.enabled);
          return !live.length ? <Empty title="No webhook yet" /> : (
            <ul className="space-y-2">
              {live.map((row) => (
                <li key={row.id} className="obs-subpanel text-sm">
                  <div className="flex flex-wrap items-center justify-between gap-2 p-3">
                    <div className="min-w-0"><span className="break-all font-mono text-xs">{row.url}</span><div className="mt-1 flex flex-wrap gap-1">{row.events.map((name) => <Badge key={name}>{name}</Badge>)}</div></div>
                    <div className="flex flex-wrap gap-2">
                      <Button aria-expanded={open === row.id} onClick={() => setOpen(open === row.id ? null : row.id)}>Deliveries</Button>
                      <Confirm trigger="New secret" title="Make a new signing secret?" confirm="Make a new one" variant="primary" busy={action.busy === `rotate-${row.id}`} onConfirm={() => rotate(row.id)}>
                        The old secret stops working at once.
                      </Confirm>
                      <Confirm trigger="Remove" title="Remove this webhook?" confirm="Remove" busy={action.busy === row.id} onConfirm={() => remove(row.id)}>Waiting messages are not sent.</Confirm>
                    </div>
                  </div>
                  {open === row.id && <Deliveries url={`${base}/${row.id}/deliveries`} />}
                </li>
              ))}
            </ul>
          );
        }}
      </Ready>
      <form onSubmit={add} className="mt-4 space-y-3 border-t border-[var(--border-subtle)] pt-4">
        <Field label="Address that receives the message"><input type="url" required value={url} onChange={(event) => setUrl(event.target.value)} placeholder="https://hooks.acme.com/crowdlens" /></Field>
        <fieldset className="space-y-1.5">
          <legend className="label">Send a message when</legend>
          {Object.entries(EVENTS).map(([name, label]) => (
            <label key={name} className="flex items-center gap-2 text-sm">
              <input type="checkbox" className="check" checked={events.includes(name)}
                onChange={(event) => setEvents(event.target.checked ? [...events, name] : events.filter((item) => item !== name))} />{label}
            </label>
          ))}
        </fieldset>
        <Button type="submit" disabled={!events.length} busy={action.busy === "add"}>Add webhook</Button>
      </form>
      <Outcome of={action} />
    </Panel>
  );
}

export function AddEnvironment({ projectId, added }: { projectId: string; added: (id: string) => Promise<void> }) {
  const [form, setForm] = useState({ name: "", base_url: "" });
  const action = useAction();
  const add = (event: React.FormEvent) => {
    event.preventDefault();
    void action.run("add", async () => {
      const env = await post<{ id: string }>(`/api/projects/${projectId}/environments`, form);
      setForm({ name: "", base_url: "" });
      await added(env.id);
      return "Added. Prove ownership to go beyond its first page.";
    });
  };
  return (
    <Panel title="Add an environment" description="For example a staging copy beside the live site.">
      <form onSubmit={add} className="space-y-3">
        <Field label="Name"><input required maxLength={100} value={form.name} onChange={(event) => setForm({ ...form, name: event.target.value })} placeholder="Staging" /></Field>
        <Field label="Address"><input type="url" required value={form.base_url} onChange={(event) => setForm({ ...form, base_url: event.target.value })} placeholder="https://staging.acme.com" /></Field>
        <Button type="submit" busy={!!action.busy}>Add environment</Button>
      </form>
      <Outcome of={action} />
    </Panel>
  );
}
