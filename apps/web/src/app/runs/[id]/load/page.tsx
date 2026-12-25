"use client";

import React, { useEffect, useState } from "react";
import { useParams } from "next/navigation";
import { OctagonX, Play, ShieldAlert } from "lucide-react";
import { AppShell } from "@/components/AppShell";
import { RunSubnav } from "@/components/RunSubnav";
import { LoadCapacityChart } from "@/components/Charts";
import { ProvenanceBadge } from "@/components/ProvenanceBadge";
import { apiFetch } from "@/lib/api";

interface LoadTestEntry {
  id: string;
  profile: string;
  target_vus: number;
  status: string;
  k6_script_text: string;
  metrics: {
    http_req_duration_p95_ms?: number;
    http_req_failed_rate?: number;
    iterations?: number;
    ux_probe_latencies_ms?: number[];
    aborted_reason?: string;
    [key: string]: unknown;
  };
}

interface RunDetail {
  manual_load_available?: boolean;
  id: string;
  mode: string;
  load_tests: LoadTestEntry[];
}

export default function RunLoadConsolePage() {
  const params = useParams<{ id: string }>();
  const runId = params?.id || "";
  const [run, setRun] = useState<RunDetail | null>(null);
  const [authorizationId, setAuthorizationId] = useState("");
  const [targetVus, setTargetVus] = useState(20);
  const [durationSec, setDurationSec] = useState(20);
  const [k6Script, setK6Script] = useState("");
  const [running, setRunning] = useState(false);
  const [aborting, setAborting] = useState(false);
  const [message, setMessage] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const loadRun = async () => {
    if (!runId) return;
    const d = await apiFetch<RunDetail>(`/api/runs/${runId}?findings_limit=0`);
    setRun(d);
    if (!k6Script && d.load_tests?.[0]?.k6_script_text) {
      setK6Script(d.load_tests[0].k6_script_text);
    }
  };

  useEffect(() => {
    if (!runId) return;
    let active = true;
    apiFetch<RunDetail>(`/api/runs/${runId}?findings_limit=0`)
      .then((d) => {
        if (!active) return;
        setRun(d);
        if (d.load_tests?.[0]?.k6_script_text) {
          setK6Script((prev) => prev || d.load_tests[0].k6_script_text);
        }
      })
      .catch((e: Error) => {
        if (active) setError(e.message);
      });
    return () => {
      active = false;
    };
  }, [runId]);

  const handleLaunchLoad = async (e: React.FormEvent) => {
    e.preventDefault();
    setError(null);
    setMessage(null);
    if (!run?.manual_load_available) return;
    if (!authorizationId.trim()) {
      setError("Enter a signed Load Authorization ID issued on your project environment page.");
      return;
    }
    setRunning(true);
    try {
      const res = await apiFetch<{ load_test_status: string; new_findings: number }>(
        `/api/runs/${runId}/load`,
        {
          method: "POST",
          body: JSON.stringify({
            authorization_id: authorizationId.trim(),
            target_vus: targetVus,
            duration_seconds: durationSec,
          }),
        }
      );
      setMessage(`Load test finished (${res.load_test_status}); ${res.new_findings} new findings recorded.`);
      await loadRun();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to run authorized load test.");
    } finally {
      setRunning(false);
    }
  };

  const handleEmergencyAbort = async () => {
    setAborting(true);
    setError(null);
    try {
      await apiFetch(`/api/runs/${runId}/load/abort`, { method: "POST" });
      setMessage("Abort requested. Check the recorded terminal status.");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to trigger emergency abort.");
    } finally {
      setAborting(false);
    }
  };

  const latest = run?.load_tests?.[0];

  return (
    <AppShell
      title="Authorized load & scalability console"
      actions={
        <button
          type="button"
          onClick={handleEmergencyAbort}
          disabled={aborting || !run?.manual_load_available}
          className="inline-flex items-center gap-1.5 rounded bg-rose-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-rose-500 disabled:opacity-60"
        >
          <OctagonX className="h-3.5 w-3.5" />
          {aborting ? "Stopping..." : "Emergency kill switch"}
        </button>
      }
    >
      {runId && <RunSubnav runId={runId} />}

      <div className="mb-5 flex flex-wrap items-center justify-between gap-3 rounded border border-[var(--prov-observed)]/40 bg-[var(--bg-surface)] px-4 py-3 text-xs text-[var(--text-primary)]">
        <div className="flex items-center gap-2">
          <ShieldAlert className="h-4 w-4 shrink-0 text-[var(--prov-observed)]" />
          <span>
            Protocol load testing via Grafana k6 requires Domain Verification, Sandbox Attestation, and a time-bounded signed Load Authorization window.
          </span>
        </div>
        <ProvenanceBadge provenance="measured" />
      </div>

      {error && (
        <div className="mb-4 rounded border border-rose-500/40 bg-rose-500/10 p-3 text-sm text-rose-300">
          {error}
        </div>
      )}
      {message && (
        <div className="mb-4 rounded border border-emerald-500/40 bg-emerald-500/10 p-3 text-sm text-emerald-300">
          {message}
        </div>
      )}

      {/* Latest Load Chart */}
      {latest && (
        <section className="mb-6 rounded border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-4">
          <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
            <div>
              <h2 className="text-sm font-semibold text-[var(--text-primary)]">
                Hybrid protocol load + real browser UX probe
              </h2>
              <p className="font-mono text-xs text-[var(--text-secondary)]">
                Status: {latest.status} · Target VUs: {latest.target_vus} · p95:{" "}
                {Math.round(latest.metrics.http_req_duration_p95_ms || 0)} ms · Error rate:{" "}
                {((latest.metrics.http_req_failed_rate || 0) * 100).toFixed(2)}%
              </p>
            </div>
          </div>
          <LoadCapacityChart
            p95Ms={Number(latest.metrics.http_req_duration_p95_ms || 0)}
            failRatePct={Number(latest.metrics.http_req_failed_rate || 0) * 100}
            uxProbeLatencies={(latest.metrics.ux_probe_latencies_ms || []).map(Number)}
            targetVus={latest.target_vus}
          />
        </section>
      )}

      {/* Launch Form + HAR->k6 Editor */}
      <form
        onSubmit={handleLaunchLoad}
        className="grid gap-5 rounded border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-5 lg:grid-cols-3"
      >
        <div className="space-y-4">
          <h2 className="text-sm font-semibold text-[var(--text-primary)]">
            Configure authorized execution
          </h2>
          <div>
            <label
              htmlFor="auth-id"
              className="mb-1 block text-xs font-medium text-[var(--text-secondary)]"
            >
              Signed Load Authorization UUID
            </label>
            <input
              id="auth-id"
              type="text"
              value={authorizationId}
              onChange={(e) => setAuthorizationId(e.target.value)}
              placeholder="xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx"
              className="w-full rounded border border-[var(--border-subtle)] bg-[var(--bg-canvas)] px-3 py-2 font-mono text-xs text-[var(--text-primary)] outline-none focus:border-[var(--accent)]"
            />
          </div>

          <div className="grid grid-cols-2 gap-3">
            <div>
              <label
                htmlFor="target-vus"
                className="mb-1 block text-xs font-medium text-[var(--text-secondary)]"
              >
                Virtual users (VUs)
              </label>
              <input
                id="target-vus"
                type="number"
                min={1}
                max={200}
                value={targetVus}
                onChange={(e) => setTargetVus(Number(e.target.value))}
                className="w-full rounded border border-[var(--border-subtle)] bg-[var(--bg-canvas)] px-3 py-2 font-mono text-xs text-[var(--text-primary)]"
              />
            </div>
            <div>
              <label
                htmlFor="duration-sec"
                className="mb-1 block text-xs font-medium text-[var(--text-secondary)]"
              >
                Duration (seconds)
              </label>
              <input
                id="duration-sec"
                type="number"
                min={10}
                max={300}
                value={durationSec}
                onChange={(e) => setDurationSec(Number(e.target.value))}
                className="w-full rounded border border-[var(--border-subtle)] bg-[var(--bg-canvas)] px-3 py-2 font-mono text-xs text-[var(--text-primary)]"
              />
            </div>
          </div>

          <button
            type="submit"
            disabled={running || !run?.manual_load_available}
            className="inline-flex w-full items-center justify-center gap-2 rounded bg-[var(--accent)] px-4 py-2 text-xs font-medium text-[var(--accent-foreground)] hover:opacity-95 disabled:opacity-60"
          >
            <Play className="h-3.5 w-3.5" />
            {!run?.manual_load_available ? "Manual dispatch unavailable" : running ? "Executing k6 + UX probe..." : "Run authorized k6 load test"}
          </button>
        </div>

        <div className="lg:col-span-2">
          <label
            htmlFor="k6-script"
            className="mb-1 block text-xs font-medium text-[var(--text-secondary)]"
          >
            Workload generated from the run&apos;s recorded requests
          </label>
          <textarea
            id="k6-script"
            rows={12}
            value={k6Script}
            readOnly
            placeholder="// Auto-generated from recorded HAR artifacts restricted to verified primary origin..."
            className="w-full rounded border border-[var(--border-subtle)] bg-[var(--bg-canvas)] p-3 font-mono text-xs text-[var(--text-primary)] outline-none focus:border-[var(--accent)]"
          />
        </div>
      </form>
    </AppShell>
  );
}
