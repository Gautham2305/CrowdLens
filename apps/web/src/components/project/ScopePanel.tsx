"use client";

import React, { useState } from "react";
import { Badge, Button, Check, Field, Notice, Outcome, Panel } from "@/components/ui";
import { apiFetch, post } from "@/lib/api";
import { plural } from "@/lib/format";
import { useAction } from "@/lib/hooks";
import type { EnvironmentInfo } from "@/lib/project";
import { useSession } from "@/lib/session";

interface Preview { asset_hosts: string[]; areas: string[]; always_refused: string[]; client_rendered: boolean }

const lines = (text: string) => [...new Set(text.split(/[\n,]/).map((line) => line.trim()).filter(Boolean))];
const text = (items?: string[]) => (items ?? []).join("\n");

/** Step two: which addresses a read-only run may open. Nothing here can allow a change. */
export function ScopePanel({ env, changed }: { env: EnvironmentInfo; changed: () => Promise<void> }) {
  const { can } = useSession();
  const saved = env.observe_scope;
  const whole = !!saved?.prefixes.includes("/");
  const chosen = whole || !!saved?.prefixes.length || !!env.observe_read_paths?.length;
  const [all, setAll] = useState(whole || !chosen);
  const [prefixes, setPrefixes] = useState(text(saved?.prefixes.filter((path) => path !== "/")));
  const [exclusions, setExclusions] = useState(text(saved?.exclusions));
  const [hosts, setHosts] = useState(text(saved?.asset_hosts));
  const [graphql, setGraphql] = useState(text(saved?.graphql_paths));
  const [sure, setSure] = useState(false);
  const [preview, setPreview] = useState<Preview | null>(null);
  const action = useAction();

  const look = () => action.run("look", async () => {
    const found = await post<Preview>(`/api/environments/${env.id}/scope/preview`);
    setPreview(found);
    setHosts(text([...new Set([...lines(hosts), ...found.asset_hosts])]));
  });
  const save = (event: React.FormEvent) => {
    event.preventDefault();
    void action.run("save", async () => {
      await apiFetch(`/api/environments/${env.id}/scope`, {
        method: "PUT",
        body: JSON.stringify({ prefixes: all ? ["/"] : lines(prefixes), exclusions: lines(exclusions), asset_hosts: lines(hosts),
          graphql_paths: lines(graphql), read_paths: env.observe_read_paths ?? [], attested: true }),
      });
      setSure(false);
      await changed();
      return "Saved. The next run follows this choice.";
    });
  };

  return (
    <Panel title="2. Choose what may be read"
      description="A read-only run opens pages and presses controls that load information. It never sends a form, signs out, buys or deletes anything."
      actions={<Badge tone={whole ? "good" : chosen ? "info" : "warn"}>{whole ? "Whole site" : chosen ? "Chosen parts" : "First page only"}</Badge>}>
      {!env.is_verified ? (
        <p className="text-sm text-[var(--text-secondary)]">Prove ownership first. With the first page alone, most personas cannot finish a task.</p>
      ) : !can("environment.scope") ? (
        <p className="text-sm text-[var(--text-secondary)]">Only the owner of this workspace can change this.</p>
      ) : (
        <form onSubmit={save} className="space-y-4">
          <div className="flex flex-wrap items-center gap-3">
            <Button busy={action.busy === "look"} onClick={look}>{action.busy === "look" ? "Reading the first page…" : "Suggest from the first page"}</Button>
            {preview && <span className="text-sm text-[var(--text-secondary)]">Found {plural(preview.areas.length, "area")} and {plural(preview.asset_hosts.length, "file host")}.</span>}
          </div>
          {preview?.client_rendered && <Notice tone="warn">This page builds itself in the browser, so its areas cannot be listed here. “Whole site” is the safer choice.</Notice>}
          {!!preview?.always_refused.length && <Notice>These addresses are never opened, whatever you choose: {preview.always_refused.join(", ")}</Notice>}
          <Check checked={all} onChange={(event) => setAll(event.target.checked)} label="Read the whole site" hint="Recommended. Use the list below for the parts to leave out." />
          {!all && (
            <Field label="Parts that may be read" hint={preview?.areas.length ? `Found on the first page: ${preview.areas.join(", ")}` : "One path per line, for example /products"}>
              <textarea rows={3} required value={prefixes} onChange={(event) => setPrefixes(event.target.value)} className="font-mono" />
            </Field>
          )}
          <Field label="Parts to leave out" hint="One path per line, for example /admin. This wins over everything above.">
            <textarea rows={2} value={exclusions} onChange={(event) => setExclusions(event.target.value)} className="font-mono" />
          </Field>
          <details>
            <summary className="cursor-pointer text-sm font-medium">Files from other hosts, and GraphQL</summary>
            <div className="mt-3 space-y-4">
              <Field label="Hosts that serve images, styles and scripts" hint="One host name per line. Pages may look broken in a report when a host is missing.">
                <textarea rows={3} value={hosts} onChange={(event) => setHosts(event.target.value)} className="font-mono" />
              </Field>
              <Field label="GraphQL paths" hint="Queries sent there are read. Mutations are always refused.">
                <textarea rows={2} value={graphql} onChange={(event) => setGraphql(event.target.value)} className="font-mono" placeholder="/graphql" />
              </Field>
            </div>
          </details>
          <Check checked={sure} onChange={(event) => setSure(event.target.checked)} label="Opening these addresses does not change data on my site." />
          <Button type="submit" variant="primary" disabled={!sure} busy={action.busy === "save"}>Save</Button>
        </form>
      )}
      <Outcome of={action} />
    </Panel>
  );
}
