"use client";

import React, { useEffect, useState } from "react";
import Link from "next/link";
import { useParams } from "next/navigation";
import { CheckCircle2, KeyRound, Lock, Play, ShieldCheck, Trash2 } from "lucide-react";
import { AppShell } from "@/components/AppShell";
import { apiFetch } from "@/lib/api";

interface EnvironmentInfo {
  id: string;
  name: string;
  base_url: string;
  origin_host: string;
  mode: string;
  is_verified: boolean;
  is_sandbox_attested: boolean;
}

interface ProjectDetail {
  id: string;
  name: string;
  primary_url: string;
  description?: string;
  environments: EnvironmentInfo[];
}

interface CredentialMeta {
  id: string;
  alias: string;
  login_url?: string;
  auth_context_hash: string;
}

interface ScheduleItem {
  id: string;
  environment_id: string;
  cron_expr: string;
  agent_count: number;
  enabled: boolean;
  next_run_at: string;
}

export default function ProjectDetailPage() {
  const params = useParams<{ id: string }>();
  const projectId = params?.id;
  const [project, setProject] = useState<ProjectDetail | null>(null);
  const [selectedEnv, setSelectedEnv] = useState<string>("");
  const [verifyMethod, setVerifyMethod] = useState<"dns_txt" | "well_known" | "meta_tag">("well_known");
  const [verifyInit, setVerifyInit] = useState<{ verification_id: string; token: string; instructions: string } | null>(null);
  const [verifyStatus, setVerifyStatus] = useState<string | null>(null);
  const [attestText, setAttestText] = useState("I confirm this environment is a non-production staging or sandbox target.");
  const [loadOwner, setLoadOwner] = useState("");
  const [loadMaxVus, setLoadMaxVus] = useState(30);
  const [loadResult, setLoadResult] = useState<string | null>(null);

  const [creds, setCreds] = useState<CredentialMeta[]>([]);
  const [credAlias, setCredAlias] = useState("staging_user");
  const [credUser, setCredUser] = useState("");
  const [credPass, setCredPass] = useState("");
  const [schedules, setSchedules] = useState<ScheduleItem[]>([]);
  const [cronExpr, setCronExpr] = useState("@daily");
  const [msg, setMsg] = useState<string | null>(null);

  const reload = async () => {
    if (!projectId) return;
    const p = await apiFetch<ProjectDetail>(`/api/projects/${projectId}`);
    setProject(p);
    const envId = selectedEnv || p.environments[0]?.id || "";
    setSelectedEnv(envId);
    if (envId) {
      apiFetch<CredentialMeta[]>(`/api/environments/${envId}/credentials`).then(setCreds).catch(() => {});
    }
    apiFetch<ScheduleItem[]>(`/api/projects/${projectId}/schedules`).then(setSchedules).catch(() => {});
  };

  useEffect(() => {
    if (!projectId) return;
    let active = true;
    apiFetch<ProjectDetail>(`/api/projects/${projectId}`)
      .then((p) => {
        if (!active) return;
        setProject(p);
        const envId = p.environments[0]?.id || "";
        setSelectedEnv((prev) => prev || envId);
        if (envId) {
          apiFetch<CredentialMeta[]>(`/api/environments/${envId}/credentials`)
            .then((c) => {
              if (active) setCreds(c);
            })
            .catch(() => {});
        }
      })
      .catch(() => {});
    apiFetch<ScheduleItem[]>(`/api/projects/${projectId}/schedules`)
      .then((s) => {
        if (active) setSchedules(s);
      })
      .catch(() => {});
    return () => {
      active = false;
    };
  }, [projectId]);

  const currentEnv = project?.environments.find((e) => e.id === selectedEnv);

  const handleInitVerify = async () => {
    if (!selectedEnv) return;
    setVerifyStatus(null);
    const res = await apiFetch<{ verification_id: string; token: string; instructions: string }>(
      `/api/environments/${selectedEnv}/verify/init`,
      { method: "POST", body: JSON.stringify({ method: verifyMethod }) }
    );
    setVerifyInit(res);
  };

  const handleCheckVerify = async () => {
    if (!selectedEnv || !verifyInit) return;
    const res = await apiFetch<{ verified: boolean; detail: string }>(
      `/api/environments/${selectedEnv}/verify/check?verification_id=${verifyInit.verification_id}`,
      { method: "POST" }
    );
    setVerifyStatus(res.detail);
    if (res.verified) await reload();
  };

  const handleSandboxAttest = async () => {
    if (!selectedEnv) return;
    setMsg(null);
    try {
      await apiFetch(`/api/environments/${selectedEnv}/sandbox-attest`, {
        method: "POST",
        body: JSON.stringify({ confirmed_non_production: true, attestation_statement: attestText }),
      });
      setMsg("Sandbox attestation recorded.");
      await reload();
    } catch (e) {
      setMsg(e instanceof Error ? e.message : "Attestation failed.");
    }
  };

  const handleCreateLoadAuth = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!selectedEnv) return;
    try {
      const res = await apiFetch<{ id: string; window_end: string }>(
        `/api/environments/${selectedEnv}/load-authorizations`,
        {
          method: "POST",
          body: JSON.stringify({ owner_name: loadOwner, max_vus: loadMaxVus, max_duration_seconds: 120, window_hours: 4 }),
        }
      );
      setLoadResult(`Signed authorization ${res.id} active until ${res.window_end}`);
      await reload();
    } catch (err) {
      setLoadResult(err instanceof Error ? err.message : "Could not issue load authorization.");
    }
  };

  const handleAddCred = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!selectedEnv) return;
    setMsg(null);
    try {
      await apiFetch(`/api/environments/${selectedEnv}/credentials`, {
        method: "POST",
        body: JSON.stringify({ alias: credAlias, username: credUser, password: credPass }),
      });
      setCredUser("");
      setCredPass("");
      setMsg("Encrypted credential saved in AES-256-GCM vault.");
      await reload();
    } catch (err) {
      setMsg(err instanceof Error ? err.message : "Failed to save credential.");
    }
  };

  const handleCreateSchedule = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!selectedEnv || !projectId) return;
    await apiFetch(`/api/projects/${projectId}/schedules`, {
      method: "POST",
      body: JSON.stringify({ environment_id: selectedEnv, cron_expr: cronExpr, agent_count: 10 }),
    });
    await reload();
  };

  return (
    <AppShell
      title={project?.name || "Project"}
      actions={
        projectId && (
          <Link
            href={`/projects/${projectId}/new-run`}
            className="inline-flex items-center gap-1.5 rounded bg-[var(--accent)] px-3 py-1.5 text-xs font-medium text-[var(--accent-foreground)]"
          >
            <Play className="h-3.5 w-3.5" />
            Configure run
          </Link>
        )
      }
    >
      {msg && (
        <div className="mb-4 rounded border border-[var(--accent)] bg-[var(--bg-surface)] px-4 py-2.5 text-xs">
          {msg}
        </div>
      )}

      {!project ? (
        <div className="obs-panel p-8 text-sm text-[var(--text-secondary)]">Loading project...</div>
      ) : (
        <div className="grid gap-6 lg:grid-cols-12">
          {/* Left: Domain Verification, Sandbox Attestation & Load Auth */}
          <div className="space-y-6 lg:col-span-7">
            <section className="obs-panel p-5">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <h2 className="text-sm font-semibold">Environment authorization &amp; safety mode</h2>
                <select
                  aria-label="Select environment"
                  value={selectedEnv}
                  onChange={(e) => setSelectedEnv(e.target.value)}
                  className="rounded border border-[var(--border-strong)] bg-[var(--bg-canvas)] px-2.5 py-1 font-mono text-xs"
                >
                  {project.environments.map((e) => (
                    <option key={e.id} value={e.id}>
                      {e.name} ({e.mode})
                    </option>
                  ))}
                </select>
              </div>

              {currentEnv && (
                <div className="mt-4 space-y-4">
                  <div className="obs-subpanel flex flex-wrap items-center justify-between gap-2 p-3 text-xs">
                    <span className="font-mono text-[var(--text-primary)]">{currentEnv.base_url}</span>
                    <div className="flex items-center gap-2 font-mono">
                      <span className="inline-flex items-center gap-1">
                        <ShieldCheck
                          className={`h-3.5 w-3.5 ${currentEnv.is_verified ? "text-[var(--prov-human)]" : "text-[var(--text-muted)]"}`}
                        />
                        {currentEnv.is_verified ? "Verified" : "Unverified"}
                      </span>
                      <span>|</span>
                      <span>{currentEnv.is_sandbox_attested ? "Sandbox attested" : "Not attested"}</span>
                    </div>
                  </div>

                  {/* Step 1: Domain Verification Wizard */}
                  <div className="space-y-2 border-t border-[var(--border-subtle)] pt-4">
                    <h3 className="text-xs font-semibold text-[var(--text-primary)]">
                      1. Verify domain ownership (unlocks Standard mode &amp; Vault)
                    </h3>
                    <div className="flex flex-wrap gap-2">
                      {(["well_known", "dns_txt", "meta_tag"] as const).map((m) => (
                        <button
                          key={m}
                          type="button"
                          onClick={() => setVerifyMethod(m)}
                          className={`rounded border px-2.5 py-1 font-mono text-xs ${
                            verifyMethod === m
                              ? "border-[var(--accent)] bg-[var(--bg-elevated)] text-[var(--text-primary)]"
                              : "border-[var(--border-subtle)] text-[var(--text-secondary)]"
                          }`}
                        >
                          {m}
                        </button>
                      ))}
                      <button
                        type="button"
                        onClick={handleInitVerify}
                        className="rounded bg-[var(--accent)] px-3 py-1 text-xs font-medium text-[var(--accent-foreground)]"
                      >
                        Generate token
                      </button>
                    </div>
                    {verifyInit && (
                      <div className="obs-subpanel space-y-2 p-3 text-xs">
                        <p className="font-mono text-[11px] break-all">{verifyInit.instructions}</p>
                        <button
                          type="button"
                          onClick={handleCheckVerify}
                          className="rounded border border-[var(--accent)] px-3 py-1 text-xs font-medium text-[var(--accent)]"
                        >
                          Check verification now
                        </button>
                      </div>
                    )}
                    {verifyStatus && <p className="font-mono text-xs text-[var(--text-secondary)]">{verifyStatus}</p>}
                  </div>

                  {/* Step 2: Sandbox Attestation */}
                  <div className="space-y-2 border-t border-[var(--border-subtle)] pt-4">
                    <h3 className="text-xs font-semibold text-[var(--text-primary)]">
                      2. Attest non-production Sandbox (unlocks sandbox payment &amp; destructive checks)
                    </h3>
                    <input
                      value={attestText}
                      onChange={(e) => setAttestText(e.target.value)}
                      className="w-full rounded border border-[var(--border-strong)] bg-[var(--bg-canvas)] px-3 py-1.5 text-xs"
                    />
                    <button
                      type="button"
                      onClick={handleSandboxAttest}
                      disabled={!currentEnv.is_verified}
                      className="rounded border border-[var(--border-strong)] px-3 py-1.5 text-xs font-medium hover:border-[var(--accent)] disabled:opacity-40"
                    >
                      Record Sandbox Attestation
                    </button>
                  </div>

                  {/* Step 3: Signed Load Authorization */}
                  <form onSubmit={handleCreateLoadAuth} className="space-y-2 border-t border-[var(--border-subtle)] pt-4">
                    <h3 className="text-xs font-semibold text-[var(--text-primary)]">
                      3. Issue signed time-windowed Load Authorization (unlocks k6 capacity testing)
                    </h3>
                    <div className="grid gap-2 sm:grid-cols-2">
                      <input
                        required
                        placeholder="Authorizing owner full name"
                        value={loadOwner}
                        onChange={(e) => setLoadOwner(e.target.value)}
                        className="rounded border border-[var(--border-strong)] bg-[var(--bg-canvas)] px-3 py-1.5 text-xs"
                      />
                      <input
                        type="number"
                        min={1}
                        max={200}
                        value={loadMaxVus}
                        onChange={(e) => setLoadMaxVus(Number(e.target.value))}
                        className="rounded border border-[var(--border-strong)] bg-[var(--bg-canvas)] px-3 py-1.5 font-mono text-xs"
                      />
                    </div>
                    <button
                      type="submit"
                      disabled={!currentEnv.is_sandbox_attested}
                      className="rounded border border-[var(--border-strong)] px-3 py-1.5 text-xs font-medium hover:border-[var(--accent)] disabled:opacity-40"
                    >
                      Sign 4-hour Load Authorization
                    </button>
                    {loadResult && <p className="font-mono text-xs text-[var(--prov-human)]">{loadResult}</p>}
                  </form>
                </div>
              )}
            </section>
          </div>

          {/* Right: Credential Vault & Scheduled Runs */}
          <div className="space-y-6 lg:col-span-5">
            <section className="obs-panel p-5">
              <div className="flex items-center gap-2">
                <Lock className="h-4 w-4 text-[var(--accent)]" />
                <h2 className="text-sm font-semibold">Encrypted credential vault</h2>
              </div>
              <p className="mt-1 text-xs text-[var(--text-secondary)]">
                Stored with per-org AES-256-GCM. Agents only receive opaque handles; plaintext values
                are substituted at the browser edge and redacted from logs and screenshots.
              </p>

              <form onSubmit={handleAddCred} className="mt-4 space-y-2.5">
                <input
                  required
                  value={credAlias}
                  onChange={(e) => setCredAlias(e.target.value)}
                  placeholder="Alias (e.g. staging_user)"
                  className="w-full rounded border border-[var(--border-strong)] bg-[var(--bg-canvas)] px-3 py-1.5 font-mono text-xs"
                />
                <input
                  required
                  value={credUser}
                  onChange={(e) => setCredUser(e.target.value)}
                  placeholder="Test account email / username"
                  className="w-full rounded border border-[var(--border-strong)] bg-[var(--bg-canvas)] px-3 py-1.5 text-xs"
                />
                <input
                  required
                  type="password"
                  value={credPass}
                  onChange={(e) => setCredPass(e.target.value)}
                  placeholder="Test account password"
                  className="w-full rounded border border-[var(--border-strong)] bg-[var(--bg-canvas)] px-3 py-1.5 text-xs"
                />
                <button
                  type="submit"
                  className="inline-flex items-center gap-1.5 rounded bg-[var(--accent)] px-3 py-1.5 text-xs font-medium text-[var(--accent-foreground)]"
                >
                  <KeyRound className="h-3.5 w-3.5" />
                  Save encrypted credential
                </button>
              </form>

              <div className="mt-4 divide-y divide-[var(--border-subtle)] text-xs">
                {creds.map((c) => (
                  <div key={c.id} className="flex items-center justify-between py-2">
                    <span className="font-mono">{c.alias}</span>
                    <button
                      type="button"
                      onClick={async () => {
                        await apiFetch(`/api/environments/${selectedEnv}/credentials/${c.id}`, { method: "DELETE" });
                        await reload();
                      }}
                      aria-label={`Delete ${c.alias}`}
                      className="text-[var(--text-muted)] hover:text-[var(--prov-reproduced)]"
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                    </button>
                  </div>
                ))}
              </div>
            </section>

            <section className="obs-panel p-5">
              <h2 className="text-sm font-semibold">Scheduled regression runs</h2>
              <form onSubmit={handleCreateSchedule} className="mt-3 flex gap-2">
                <select
                  value={cronExpr}
                  onChange={(e) => setCronExpr(e.target.value)}
                  className="flex-1 rounded border border-[var(--border-strong)] bg-[var(--bg-canvas)] px-2.5 py-1.5 font-mono text-xs"
                >
                  <option value="@hourly">@hourly</option>
                  <option value="@daily">@daily</option>
                  <option value="@weekly">@weekly</option>
                </select>
                <button
                  type="submit"
                  className="rounded border border-[var(--border-strong)] px-3 py-1.5 text-xs font-medium hover:border-[var(--accent)]"
                >
                  Add schedule
                </button>
              </form>
              <div className="mt-3 space-y-2 text-xs">
                {schedules.map((s) => (
                  <div key={s.id} className="obs-subpanel flex items-center justify-between p-2.5 font-mono">
                    <span>{s.cron_expr} ({s.agent_count} agents)</span>
                    <CheckCircle2 className="h-3.5 w-3.5 text-[var(--prov-human)]" />
                  </div>
                ))}
              </div>
            </section>
          </div>
        </div>
      )}
    </AppShell>
  );
}
