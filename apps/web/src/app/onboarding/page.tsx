"use client";

import React, { useState } from "react";
import { useRouter } from "next/navigation";
import { AppShell } from "@/components/AppShell";
import { Button, Field, Outcome, Panel } from "@/components/ui";
import { post } from "@/lib/api";
import { useAction } from "@/lib/hooks";

export default function OnboardingPage() {
  const router = useRouter();
  const [form, setForm] = useState({ name: "", primary_url: "", description: "" });
  const create = useAction();
  const set = (key: keyof typeof form) => (event: React.ChangeEvent<HTMLInputElement | HTMLTextAreaElement>) =>
    setForm({ ...form, [key]: event.target.value });

  const submit = (event: React.FormEvent) => {
    event.preventDefault();
    void create.run("create", async () => {
      const project = await post<{ id: string }>("/api/projects", form);
      router.push(`/projects/${project.id}`);
    });
  };

  return (
    <AppShell title="Add a project">
      <Panel className="mx-auto max-w-xl" title="Which application should CrowdLens test?"
        description="A new project can only read its first page. After you prove that the site is yours, you choose what else may be read or tested.">
        <form onSubmit={submit} className="space-y-4">
          <Field label="Project name"><input required minLength={2} maxLength={200} value={form.name} onChange={set("name")} placeholder="Acme web app" /></Field>
          <Field label="Address" hint="The page where a visitor starts. It must be reachable from the internet.">
            <input type="url" required value={form.primary_url} onChange={set("primary_url")} placeholder="https://staging.acme.com" />
          </Field>
          <Field label="Notes (optional)"><textarea rows={3} value={form.description} onChange={set("description")} placeholder="What the application is for, and which tasks matter most" /></Field>
          <Button type="submit" variant="primary" busy={!!create.busy}>{create.busy ? "Adding project…" : "Add project"}</Button>
          <Outcome of={create} />
        </form>
      </Panel>
    </AppShell>
  );
}
