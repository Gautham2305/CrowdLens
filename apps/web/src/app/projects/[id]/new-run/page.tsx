"use client";

import React, { useEffect, useState } from "react";
import { useParams, useRouter } from "next/navigation";
import { AppShell } from "@/components/AppShell";
import { apiFetch } from "@/lib/api";

interface ProjectDetail {
  id: string;
  name: string;
  environments: Array<{ id: string; name: string; base_url: string; mode: string; is_verified: boolean }>;
}

interface CostEstimate {
  agent_count: number;
  credits_required: number;
  estimated_variable_cost_usd: number;
  max_budget_cap_usd: number;
}

const ALL_ENGINES = [
  "functional",
  "usability",
  "accessibility",
  "responsive",
  "cross_browser",
  "performance",
  "payments",
  "load",
  "security_hygiene",
];

export default function NewRunConfiguratorPage() {
  const params = useParams<{ id: string }>();
  const router = useRouter();
  const [project, setProject] = useState<ProjectDetail | null>(null);
  const [envId, setEnvId] = useState("");
  const [agentCount, setAgentCount] = useState(20);
  const [concurrency, setConcurrency] = useState(2);
  const [selectedEngines, setSelectedEngines] = useState<string[]>(ALL_ENGINES);
  const [estimate, setEstimate] = useState<CostEstimate | null>(null);
  const [launching, setLaunching] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!params?.id) return;
    apiFetch<ProjectDetail>(`/api/projects/${params.id}`)
      .then((p) => {
        setProject(p);
        if (p.environments[0]) setEnvId(p.environments[0].id);
      })
      .catch(() => {});
  }, [params?.id]);

  useEffect(() => {
    apiFetch<CostEstimate>("/api/runs/estimate", {
      method: "POST",
      body: JSON.stringify({ agent_count: agentCount }),
    })
      .then(setEstimate)
      .catch(() => {});
  }, [agentCount]);

  const toggleEngine = (eng: string) => {
    setSelectedEngines((prev) =>
      prev.includes(eng) ? prev.filter((x) => x !== eng) : [...prev, eng]
    );
  };

  const handleLaunch = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!envId) return;
    setError(null);
    setLaunching(true);
    try {
      const res = await apiFetch<{ id: string }>("/api/runs", {
        method: "POST",
        body: JSON.stringify({
          environment_id: envId,
          agent_count: agentCount,
          concurrency,
          focus_areas: selectedEngines,
        }),
      });
      router.push(`/runs/${res.id}/live`);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not launch simulation.");
      setLaunching(false);
    }
  };

  return (
    <AppShell title={`Configure simulation — ${project?.name || ""}`}>
      <form onSubmit={handleLaunch} className="grid gap-6 lg:grid-cols-12">
        <div className="obs-panel space-y-6 p-6 lg:col-span-8">
          <div>
            <label htmlFor="env-select" className="block text-xs font-medium text-[var(--text-secondary)]">
              Target environment
            </label>
            <select
              id="env-select"
              value={envId}
              onChange={(e) => setEnvId(e.target.value)}
              className="mt-1.5 w-full rounded border border-[var(--border-strong)] bg-[var(--bg-canvas)] px-3 py-2 font-mono text-sm"
            >
              {project?.environments.map((e) => (
                <option key={e.id} value={e.id}>
                  {e.name} — {e.base_url} [{e.mode}]
                </option>
              ))}
            </select>
          </div>

          <div className="grid gap-5 sm:grid-cols-2">
            <div>
              <div className="flex justify-between text-xs">
                <label htmlFor="agent-slider" className="font-medium text-[var(--text-secondary)]">
                  Autonomous personas
                </label>
                <span className="font-mono font-semibold">{agentCount} agents</span>
              </div>
              <input
                id="agent-slider"
                type="range"
                min={1}
                max={20}
                value={agentCount}
                onChange={(e) => setAgentCount(Number(e.target.value))}
                className="mt-2 w-full accent-[var(--accent)]"
              />
              <p className="mt-1 text-[11px] text-[var(--text-muted)]">
                Dynamically sampled via pairwise coverage across app-specific dimensions and mechanical constraints.
              </p>
            </div>

            <div>
              <div className="flex justify-between text-xs">
                <label htmlFor="conc-slider" className="font-medium text-[var(--text-secondary)]">
                  Browser batch concurrency
                </label>
                <span className="font-mono font-semibold">{concurrency} parallel</span>
              </div>
              <input
                id="conc-slider"
                type="range"
                min={1}
                max={4}
                value={concurrency}
                onChange={(e) => setConcurrency(Number(e.target.value))}
                className="mt-2 w-full accent-[var(--accent)]"
              />
              <p className="mt-1 text-[11px] text-[var(--text-muted)]">
                Recommended 2–3 on 16 GB RAM hosts so 20 independent sessions execute cleanly in batches.
              </p>
            </div>
          </div>

          <div>
            <span className="block text-xs font-medium text-[var(--text-secondary)]">
              Testing engines (applicability &amp; authorization verified automatically)
            </span>
            <div className="mt-2 grid gap-2 sm:grid-cols-3">
              {ALL_ENGINES.map((eng) => {
                const active = selectedEngines.includes(eng);
                return (
                  <label
                    key={eng}
                    className={`flex cursor-pointer items-center gap-2 rounded border px-3 py-2 font-mono text-xs ${
                      active
                        ? "border-[var(--accent)] bg-[var(--bg-elevated)] text-[var(--text-primary)]"
                        : "border-[var(--border-subtle)] text-[var(--text-muted)]"
                    }`}
                  >
                    <input
                      type="checkbox"
                      checked={active}
                      onChange={() => toggleEngine(eng)}
                      className="accent-[var(--accent)]"
                    />
                    <span>{eng}</span>
                  </label>
                );
              })}
            </div>
          </div>
        </div>

        {/* Right: Pre-Run Credit & Cost Estimate */}
        <div className="obs-panel flex flex-col justify-between p-6 lg:col-span-4">
          <div>
            <h2 className="text-sm font-semibold">Pre-run telemetry estimate</h2>
            <dl className="mt-4 space-y-3 text-xs">
              <div className="flex justify-between border-b border-[var(--border-subtle)] pb-2">
                <dt className="text-[var(--text-secondary)]">Credits reserved</dt>
                <dd className="font-mono font-semibold">{estimate?.credits_required ?? agentCount}</dd>
              </div>
              <div className="flex justify-between border-b border-[var(--border-subtle)] pb-2">
                <dt className="text-[var(--text-secondary)]">Est. AI variable cost</dt>
                <dd className="font-mono">${estimate?.estimated_variable_cost_usd.toFixed(2) ?? "—"}</dd>
              </div>
              <div className="flex justify-between border-b border-[var(--border-subtle)] pb-2">
                <dt className="text-[var(--text-secondary)]">Hard spend ceiling</dt>
                <dd className="font-mono">${estimate?.max_budget_cap_usd.toFixed(2) ?? "4.50"}</dd>
              </div>
            </dl>
            <p className="mt-3 text-[11px] text-[var(--text-muted)]">
              Unused reserved credits are automatically refunded to your ledger if a run completes
              early or is cancelled.
            </p>
            {error && (
              <p role="alert" className="mt-3 text-xs text-[var(--prov-reproduced)]">
                {error}
              </p>
            )}
          </div>

          <button
            type="submit"
            disabled={launching || !envId}
            className="mt-6 w-full rounded bg-[var(--accent)] px-4 py-2.5 text-sm font-medium text-[var(--accent-foreground)] hover:bg-[var(--accent-hover)] disabled:opacity-50"
          >
            {launching ? "Starting simulation..." : "Launch autonomous simulation"}
          </button>
        </div>
      </form>
    </AppShell>
  );
}
