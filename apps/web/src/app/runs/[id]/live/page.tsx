"use client";

import React, { useEffect, useState } from "react";
import Link from "next/link";
import { useParams } from "next/navigation";
import { AlertOctagon, BarChart3, FileText, Gauge, OctagonX, Radio, Zap } from "lucide-react";
import { AppShell } from "@/components/AppShell";
import { ProvenanceBadge, SeverityBadge } from "@/components/ProvenanceBadge";
import { ActiveAgentMarker, StateGraphCanvas, StateNodeData, GraphEdgeData } from "@/components/StateGraphCanvas";
import { apiFetch } from "@/lib/api";

interface RunDetail {
  id: string;
  status: string;
  mode: string;
  agent_count: number;
  actual_cost_usd: number;
  app_graph?: { states?: StateNodeData[]; edges?: GraphEdgeData[] } | null;
  personas: Array<{
    id: string;
    name: string;
    behavioral_profile: { input_modality: string; reading_mode: string; device: { name: string } };
  }>;
  sessions: Array<{
    id: string;
    persona_id: string;
    status: string;
    outcome: string | null;
    outcome_verified: boolean;
    frustration_score: number;
    modeled_human_ms: number;
    step_count: number;
  }>;
  findings: Array<{
    id: string;
    title: string;
    severity: string;
    provenance: string;
    engine: string;
  }>;
}

interface LiveStepEvent {
  session_id: string;
  persona_id: string;
  persona_name: string;
  step_index: number;
  state_signature: string;
  action_type: string;
  frustration: number;
}

export default function LiveControlCenterPage() {
  const params = useParams<{ id: string }>();
  const runId = params?.id;
  const [run, setRun] = useState<RunDetail | null>(null);
  const [phase, setPhase] = useState<string>("initializing");
  const [states, setStates] = useState<StateNodeData[]>([]);
  const [edges, setEdges] = useState<GraphEdgeData[]>([]);
  const [agentPositions, setAgentPositions] = useState<Record<string, ActiveAgentMarker>>({});
  const [screencasts, setScreencasts] = useState<Record<string, { persona_name: string; jpeg_b64: string }>>({});
  const [liveSteps, setLiveSteps] = useState<LiveStepEvent[]>([]);
  const [cancelling, setCancelling] = useState(false);
  const [snapshotError, setSnapshotError] = useState("");
  const [actionError, setActionError] = useState("");
  const [streamError, setStreamError] = useState("");

  const loadRun = async () => {
    if (!runId) return;
    const d = await apiFetch<RunDetail>(`/api/runs/${runId}`);
    setRun(d);
    setPhase(d.status);
    if (d.app_graph?.states) setStates(d.app_graph.states);
    if (d.app_graph?.edges) setEdges(d.app_graph.edges);
  };

  useEffect(() => {
    if (!runId) return;
    let active = true;
    let generation = 0;
    let latestEvent = 0;
    let phaseSeen = false;
    setRun(null);
    setLiveSteps([]);
    setAgentPositions({});
    setScreencasts({});
    setStates([]);
    setEdges([]);
    setPhase("initializing");
    setActionError("");
    setStreamError("");
    const fetchSnapshot = () => {
      const current = ++generation;
      apiFetch<RunDetail>(`/api/runs/${runId}`)
        .then((d) => {
          if (!active || current !== generation) return;
          setSnapshotError("");
          setRun(d);
          if (!phaseSeen || !["queued", "running"].includes(d.status)) setPhase(d.status);
          if (d.app_graph?.states) setStates(d.app_graph.states);
          if (d.app_graph?.edges) setEdges(d.app_graph.edges);
        })
        .catch(() => {
          if (active && current === generation) setSnapshotError("Could not refresh this run. Check your session and workspace access.");
        });
    };
    fetchSnapshot();

    const es = new EventSource(`/api/runs/${runId}/events`);
    es.onopen = () => { if (active) setStreamError(""); };
    es.onerror = () => {
      if (active) setStreamError(es.readyState === EventSource.CLOSED
        ? "Live updates stopped. Check your session." : "Reconnecting to live updates…");
    };
    es.onmessage = (ev) => {
      if (!active) return;
      try {
        const msg = JSON.parse(ev.data);
        // Status frames inherit the last browser cursor and must still be processed.
        if (msg.type === "phase" || msg.type === "agent_step") {
          const id = Number(ev.lastEventId);
          if (id && id <= latestEvent) return;
          if (id) latestEvent = id;
        }
        if (msg.type === "phase") {
          phaseSeen = true;
          setPhase(msg.phase);
        }
        if (msg.type === "app_model") {
          setStates(msg.states || []);
          setEdges(msg.edges || []);
        }
        if (msg.type === "agent_step") {
          setLiveSteps((prev) => [msg, ...prev].slice(0, 40));
          setAgentPositions((prev) => ({
            ...prev,
            [msg.persona_id]: {
              persona_id: msg.persona_id,
              persona_name: msg.persona_name,
              state_signature: msg.state_signature,
              frustration: msg.frustration,
            },
          }));
        }
        if (msg.type === "screencast_frame") {
          setScreencasts((prev) => ({
            ...prev,
            [msg.session_id]: { persona_name: msg.persona_name, jpeg_b64: msg.jpeg_b64 },
          }));
        }
        if (["connected", "status", "completed"].includes(msg.type)) {
          if (typeof msg.status === "string" && (!phaseSeen || msg.type === "completed")) setPhase(msg.status);
          if (["completed", "failed", "cancelled"].includes(msg.status) || msg.type === "completed") {
            es.close();
            window.clearInterval(pollId);
            fetchSnapshot();
          }
        }
      } catch {
        setStreamError("An update could not be read. Check the saved run for the latest status.");
      }
    };
    const pollId = window.setInterval(() => {
      fetchSnapshot();
    }, 5000);
    return () => {
      active = false;
      es.close();
      window.clearInterval(pollId);
    };
  }, [runId]);

  const handleAbort = async () => {
    if (!runId) return;
    setCancelling(true);
    setActionError("");
    try {
      await apiFetch(`/api/runs/${runId}/cancel`, { method: "POST" });
      await loadRun();
    } catch {
      setActionError("Could not confirm cancellation. Check the run status before trying again.");
    } finally {
      setCancelling(false);
    }
  };

  const sessionByPersona = new Map((run?.sessions || []).map((s) => [s.persona_id, s]));

  return (
    <AppShell
      title={`Live Control Center — ${runId?.slice(0, 8)}`}
      actions={
        <div className="flex flex-wrap items-center gap-2">
          <Link href={`/runs/${runId}/journeys`} className="inline-flex items-center gap-1 rounded border border-[var(--border-subtle)] px-2.5 py-1.5 text-xs hover:bg-[var(--bg-elevated)]">
            <BarChart3 className="h-3.5 w-3.5" /> Journeys
          </Link>
          <Link href={`/runs/${runId}/performance`} className="inline-flex items-center gap-1 rounded border border-[var(--border-subtle)] px-2.5 py-1.5 text-xs hover:bg-[var(--bg-elevated)]">
            <Gauge className="h-3.5 w-3.5" /> Performance
          </Link>
          <Link href={`/runs/${runId}/load`} className="inline-flex items-center gap-1 rounded border border-[var(--border-subtle)] px-2.5 py-1.5 text-xs hover:bg-[var(--bg-elevated)]">
            <Zap className="h-3.5 w-3.5" /> Load
          </Link>
          <Link href={`/runs/${runId}/report`} className="inline-flex items-center gap-1 rounded bg-[var(--accent)] px-2.5 py-1.5 text-xs font-medium text-[var(--accent-foreground)]">
            <FileText className="h-3.5 w-3.5" /> Report
          </Link>
          {run && (run.status === "queued" || run.status === "running") && (
            <button
              type="button"
              onClick={handleAbort}
              disabled={cancelling}
              className="inline-flex items-center gap-1 rounded border border-[var(--prov-reproduced)] px-2.5 py-1.5 text-xs font-medium text-[var(--prov-reproduced)]"
            >
              <OctagonX className="h-3.5 w-3.5" />
              {cancelling ? "Aborting..." : "Abort run"}
            </button>
          )}
        </div>
      }
    >
      <div className="space-y-6">
        {(snapshotError || actionError || streamError) && <p role="status">{actionError || snapshotError || streamError}</p>}
        {/* Telemetry Strip */}
        <div className="grid gap-3 sm:grid-cols-4">
          <div className="obs-panel p-3.5">
            <div className="flex items-center gap-1.5 text-xs text-[var(--text-secondary)]">
              <Radio className="h-3.5 w-3.5 text-[var(--accent)]" /> Pipeline phase
            </div>
            <div className="mt-1 font-mono text-base font-semibold">{phase}</div>
          </div>
          <div className="obs-panel p-3.5">
            <div className="text-xs text-[var(--text-secondary)]">Discovered states</div>
            <div className="mt-1 font-mono text-base font-semibold">{states.length}</div>
          </div>
          <div className="obs-panel p-3.5">
            <div className="text-xs text-[var(--text-secondary)]">Verified findings</div>
            <div className="mt-1 font-mono text-base font-semibold">{run?.findings.length ?? 0}</div>
          </div>
          <div className="obs-panel p-3.5">
            <div className="text-xs text-[var(--text-secondary)]">Measured LLM spend</div>
            <div className="mt-1 font-mono text-base font-semibold">
              ${(run?.actual_cost_usd ?? 0).toFixed(4)}
            </div>
          </div>
        </div>

        {/* Observatory Split: Live State Graph + Browser Viewport Stream */}
        <div className="grid gap-6 lg:grid-cols-12">
          <section className="obs-panel p-4 lg:col-span-7">
            <div className="mb-3 flex items-center justify-between">
              <h2 className="text-sm font-semibold">Live discovered application state graph</h2>
              <span className="font-mono text-[11px] text-[var(--text-muted)]">
                {Object.keys(agentPositions).length} active markers
              </span>
            </div>
            <StateGraphCanvas
              states={states}
              edges={edges}
              activeAgents={Object.values(agentPositions)}
            />
          </section>

          <section className="obs-panel flex flex-col p-4 lg:col-span-5">
            <h2 className="mb-3 text-sm font-semibold">Live CDP browser viewport previews</h2>
            {Object.keys(screencasts).length > 0 ? (
              <div className="grid flex-1 gap-3 sm:grid-cols-2">
                {Object.entries(screencasts).map(([sid, frame]) => (
                  <div key={sid} className="overflow-hidden rounded border border-[var(--border-subtle)] bg-[var(--bg-canvas)]">
                    <div className="border-b border-[var(--border-subtle)] px-2 py-1 font-mono text-[10px] text-[var(--text-secondary)]">
                      {frame.persona_name}
                    </div>
                    <img
                      src={`data:image/jpeg;base64,${frame.jpeg_b64}`}
                      alt={`Live preview for ${frame.persona_name}`}
                      className="h-36 w-full object-cover object-top"
                    />
                  </div>
                ))}
              </div>
            ) : (
              <div className="flex flex-1 flex-col items-center justify-center rounded border border-dashed border-[var(--border-subtle)] p-6 text-center text-xs text-[var(--text-muted)]">
                <p>
                  {run?.status === "completed"
                    ? "Run finished. Open any persona session below to inspect synchronized step screenshots, Set-of-Mark overlays, HAR, and trace."
                    : "Live frames are unavailable on private workers. Progress comes from saved run status."}
                </p>
              </div>
            )}
          </section>
        </div>

        {/* 20-Agent Mechanical Swimlanes */}
        <section className="obs-panel overflow-hidden">
          <div className="border-b border-[var(--border-subtle)] px-5 py-3">
            <h2 className="text-sm font-semibold">
              Persona population swimlanes ({run?.personas.length ?? 0} generated)
            </h2>
          </div>
          <div className="overflow-x-auto">
            <table className="w-full border-collapse text-left text-xs">
              <thead>
                <tr className="border-b border-[var(--border-subtle)] bg-[var(--bg-elevated)] text-[var(--text-secondary)]">
                  <th className="px-4 py-2.5 font-medium">Persona</th>
                  <th className="px-4 py-2.5 font-medium">Enforced constraints</th>
                  <th className="px-4 py-2.5 font-medium">Status</th>
                  <th className="px-4 py-2.5 font-medium">Frustration</th>
                  <th className="px-4 py-2.5 font-medium">Modeled KLM</th>
                  <th className="px-4 py-2.5 font-medium text-right">Replay</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-[var(--border-subtle)]">
                {(run?.personas || []).map((p) => {
                  const sess = sessionByPersona.get(p.id);
                  const mod = p.behavioral_profile.input_modality;
                  const modLabel =
                    mod === "ax_tree_probe"
                      ? "AX-tree-only probe (no screenshots; not a real screen reader)"
                      : mod;
                  return (
                    <tr key={p.id} className="hover:bg-[var(--bg-elevated)]/40">
                      <td className="px-4 py-2.5 font-medium">{p.name}</td>
                      <td className="px-4 py-2.5 font-mono text-[11px] text-[var(--text-secondary)]">
                        {p.behavioral_profile.device?.name} | {modLabel} | {p.behavioral_profile.reading_mode}
                      </td>
                      <td className="px-4 py-2.5 font-mono">{sess?.status || "queued"}</td>
                      <td className="px-4 py-2.5">
                        <div className="flex items-center gap-2 font-mono">
                          <span className="h-1.5 w-16 overflow-hidden rounded bg-[var(--bg-elevated)]">
                            <span
                              className="block h-full"
                              style={{
                                width: `${Math.min(100, Math.round((sess?.frustration_score ?? 0) * 100))}%`,
                                backgroundColor:
                                  (sess?.frustration_score ?? 0) >= 0.7
                                    ? "var(--prov-reproduced)"
                                    : "var(--accent)",
                              }}
                            />
                          </span>
                          <span>{(sess?.frustration_score ?? 0).toFixed(2)}</span>
                        </div>
                      </td>
                      <td className="px-4 py-2.5 font-mono">
                        {sess ? `${(sess.modeled_human_ms / 1000).toFixed(1)}s` : "—"}
                      </td>
                      <td className="px-4 py-2.5 text-right">
                        {sess && (
                          <Link
                            href={`/runs/${runId}/agents/${sess.id}`}
                            className="text-[var(--accent)] hover:underline"
                          >
                            Inspect replay
                          </Link>
                        )}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </section>

        {/* Bottom Split: Live Event Ticker & Findings */}
        <div className="grid gap-6 lg:grid-cols-2">
          <section className="obs-panel p-4">
            <h2 className="mb-3 text-sm font-semibold">Available action events</h2>
            <div className="max-h-64 space-y-2 overflow-y-auto font-mono text-[11px]">
              {liveSteps.map((s, idx) => (
                <div key={idx} className="obs-subpanel p-2.5">
                  <div className="flex justify-between text-[var(--accent)]">
                    <span>{s.persona_name} · step {s.step_index} ({s.action_type})</span>
                    <span>frust {s.frustration.toFixed(2)}</span>
                  </div>
                </div>
              ))}
              {liveSteps.length === 0 && (
                <p className="text-xs text-[var(--text-muted)]">No live action events. Open the saved session to inspect recorded steps.</p>
              )}
            </div>
          </section>

          <section className="obs-panel p-4">
            <div className="mb-3 flex items-center justify-between">
              <h2 className="text-sm font-semibold">Discovered findings ({run?.findings.length ?? 0})</h2>
              <AlertOctagon className="h-4 w-4 text-[var(--prov-reproduced)]" />
            </div>
            <div className="max-h-64 divide-y divide-[var(--border-subtle)] overflow-y-auto text-xs">
              {(run?.findings || []).map((f) => (
                <Link
                  key={f.id}
                  href={`/runs/${runId}/findings/${f.id}`}
                  className="block py-2.5 hover:bg-[var(--bg-elevated)]/40"
                >
                  <div className="flex items-center gap-2">
                    {f.severity !== "unrated" && <SeverityBadge severity={f.severity} />}
                    <ProvenanceBadge provenance={f.provenance} />
                    <span className="font-mono text-[11px] text-[var(--text-muted)]">{f.engine}</span>
                  </div>
                  <div className="mt-1 font-medium text-[var(--text-primary)]">{f.title}</div>
                </Link>
              ))}
            </div>
          </section>
        </div>
      </div>
    </AppShell>
  );
}
