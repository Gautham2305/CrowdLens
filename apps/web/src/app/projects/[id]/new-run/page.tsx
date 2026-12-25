"use client";

import React, { useEffect, useRef, useState } from "react";
import Link from "next/link";
import { useParams, useRouter } from "next/navigation";
import { AppShell } from "@/components/AppShell";
import { Button, Check, Field, Notice, Outcome, Panel, Ready } from "@/components/ui";
import { apiFetch, messageOf, post } from "@/lib/api";
import { plural } from "@/lib/format";
import { useAction, useResource } from "@/lib/hooks";
import type { ProjectDetail } from "@/lib/project";
import { ENGINES, modeName } from "@/lib/runs";

interface Preview {
  agent_count: number;
  credits_required: number;
  available_credits: number;
  expected_wait_minutes: number | null;
  blocking_reason: string | null;
}

const ABOUT: Record<string, string> = {
  functional: "Errors, dead links and controls that do nothing",
  usability: "Where personas hesitate, get lost or give up",
  accessibility: "Keyboard use, names, contrast and focus",
  responsive: "Layout on phones, tablets and wide screens",
  cross_browser: "Differences in Firefox and Safari's engine",
  performance: "Loading and response times in our lab",
  payments: "Prices that disagree. Checkout only on a sandbox",
  load: "Many visitors at once. Only with your permission",
  security_hygiene: "Exposed data, unsafe links and settings",
};

export default function NewRunPage() {
  const { id } = useParams<{ id: string }>();
  const router = useRouter();
  const project = useResource<ProjectDetail>(`/api/projects/${id}`);
  const [chosen, setChosen] = useState<string | null>(null);
  const [seats, setSeats] = useState(10);
  const [checks, setChecks] = useState<string[]>(Object.keys(ENGINES));
  const [preview, setPreview] = useState<{ key: string; data: Preview | null; error: string | null } | null>(null);
  const launch = useAction();
  const pending = useRef<{ key: string; body: string } | null>(null);
  const env = project.data?.environments.find((item) => item.id === chosen) ?? project.data?.environments[0];
  const key = env ? `${env.id}:${seats}` : "";

  useEffect(() => {
    if (!env) return;
    let active = true;
    const timer = setTimeout(() => {
      post<Preview>("/api/runs/estimate", { agent_count: seats, environment_id: env.id })
        .then((data) => { if (active) setPreview({ key, data, error: null }); })
        .catch((error) => { if (active) setPreview({ key, data: null, error: messageOf(error) }); });
    }, 250);
    return () => { active = false; clearTimeout(timer); };
  }, [env, seats, key]);

  const current = preview?.key === key ? preview : null;
  const ready = !!current?.data && !current.data.blocking_reason && checks.length > 0;
  const narrow = env && !env.is_sandbox_attested && !env.observe_scope?.prefixes.length && !env.observe_read_paths?.length;

  const start = (event: React.FormEvent) => {
    event.preventDefault();
    if (!env || !ready) return;
    void launch.run("start", async () => {
      const body = JSON.stringify({ environment_id: env.id, agent_count: seats,
        focus_areas: checks.length === Object.keys(ENGINES).length ? [] : checks });
      // A repeated click or a lost answer must not start and charge a second run.
      if (pending.current?.body !== body) pending.current = { key: crypto.randomUUID(), body };
      const run = await apiFetch<{ id: string }>("/api/runs", { method: "POST", headers: { "Idempotency-Key": pending.current.key }, body });
      router.push(`/runs/${run.id}/live`);
    });
  };

  return (
    <AppShell title={project.data ? `New run of ${project.data.name}` : "New run"}>
      <Ready of={project}>
        {(data) => (
          <form onSubmit={start} className="grid gap-6 lg:grid-cols-[minmax(0,2fr)_minmax(0,1fr)]">
            <Panel className="space-y-6">
              <Field label="Environment" hint={env && `${modeName(env.is_verified ? env.mode : "observe")}. ${env.is_sandbox_attested ? "Personas may submit forms on this copy." : "Personas read and press harmless controls. They never submit a form."}`}>
                <select value={env?.id ?? ""} onChange={(event) => setChosen(event.target.value)}>
                  {data.environments.map((item) => <option key={item.id} value={item.id}>{item.name}: {item.base_url}</option>)}
                </select>
              </Field>
              {narrow && (
                <Notice tone="warn">
                  Personas can open only the first page here, so most of them will not finish a task.{" "}
                  <Link className="link" href={`/projects/${id}`}>{env.is_verified ? "Choose what may be read" : "Prove that the site is yours"}</Link>
                </Notice>
              )}
              <Field label={`Personas: ${seats}`} hint="Each one gets a different goal, background and device. More personas cover more of the application.">
                <input type="range" min={1} max={20} value={seats} onChange={(event) => setSeats(event.target.valueAsNumber)} className="accent-[var(--accent)]" />
              </Field>
              <fieldset>
                <legend className="label">Checks</legend>
                <div className="grid gap-3 sm:grid-cols-2">
                  {Object.entries(ENGINES).map(([engine, name]) => (
                    <Check key={engine} checked={checks.includes(engine)} label={name} hint={ABOUT[engine]}
                      onChange={(event) => setChecks(event.target.checked ? [...checks, engine] : checks.filter((item) => item !== engine))} />
                  ))}
                </div>
              </fieldset>
            </Panel>

            <Panel title="Before you start" className="self-start lg:sticky lg:top-6">
              <dl className="space-y-3 text-sm">
                <div className="flex justify-between gap-3"><dt className="text-[var(--text-secondary)]">Reserved now</dt><dd className="font-medium">{plural(seats, "credit")}</dd></div>
                <div className="flex justify-between gap-3"><dt className="text-[var(--text-secondary)]">You have</dt><dd>{current?.data ? plural(current.data.available_credits, "credit") : "…"}</dd></div>
                <div className="flex justify-between gap-3">
                  <dt className="text-[var(--text-secondary)]">Expected wait</dt>
                  <dd>{!current?.data ? "…" : current.data.expected_wait_minutes === null ? "Not known" : current.data.expected_wait_minutes ? `About ${current.data.expected_wait_minutes} min` : "Starts at once"}</dd>
                </div>
              </dl>
              <p className="hint">You pay only for personas that the application answered. The rest of the reservation comes back.</p>
              <div className="mt-4 space-y-3">
                <Notice tone="warn">{current?.data?.blocking_reason}</Notice>
                <Notice tone="bad">{current?.error}</Notice>
                {!checks.length && <Notice tone="warn">Choose at least one check.</Notice>}
                <Button type="submit" variant="primary" className="w-full" disabled={!ready} busy={!!launch.busy}>{launch.busy ? "Starting…" : "Start run"}</Button>
              </div>
              <Outcome of={launch} />
            </Panel>
          </form>
        )}
      </Ready>
    </AppShell>
  );
}
