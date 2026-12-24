"use client";

import React, { useEffect, useState } from "react";
import Link from "next/link";
import { useParams } from "next/navigation";
import { Download, MessageSquare, Send } from "lucide-react";
import { AppShell } from "@/components/AppShell";
import { ProvenanceBadge } from "@/components/ProvenanceBadge";
import { apiFetch } from "@/lib/api";

interface SessionReplayData {
  interview_available?: boolean;
  session: {
    id: string;
    status: string;
    outcome: string;
    outcome_verified: boolean;
    frustration_score: number;
    modeled_human_ms: number;
    measured_latency_ms: number;
    abandonment_cause: string | null;
    trace_artifact_sha256: string | null;
    har_artifact_sha256: string | null;
    video_artifact_sha256: string | null;
  };
  persona: {
    id: string;
    name: string;
    narrative: { background?: string; expectations?: string[]; abandonment_triggers?: string[] };
    behavioral_profile: Record<string, unknown>;
  };
  steps: Array<{
    step_index: number;
    url: string;
    action_type: string;
    locator_bundle: Record<string, unknown>;
    policy_decision: { allowed?: boolean; risk?: string; reason?: string };
    think_aloud: string | null;
    frustration_after: number;
    klm_ms: number;
    page_latency_ms: number;
    screenshot_sha256: string | null;
    som_screenshot_sha256: string | null;
  }>;
}

export default function AgentReplayPage() {
  const params = useParams<{ id: string; sessionId: string }>();
  const runId = params?.id;
  const sessionId = params?.sessionId;
  const [data, setData] = useState<SessionReplayData | null>(null);
  const [selectedStep, setSelectedStep] = useState(0);
  const [showSom, setShowSom] = useState(true);
  const [question, setQuestion] = useState("");
  const [messages, setMessages] = useState<Array<{ q: string; a: string; cited: number[] }>>([]);
  const [asking, setAsking] = useState(false);

  useEffect(() => {
    if (!runId || !sessionId) return;
    apiFetch<SessionReplayData>(`/api/runs/${runId}/agents/${sessionId}`)
      .then(setData)
      .catch(() => {});
  }, [runId, sessionId]);

  const handleInterview = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!question.trim() || !runId || !sessionId) return;
    const q = question.trim();
    setQuestion("");
    setAsking(true);
    try {
      const res = await apiFetch<{ answer: string; cited_step_indices: number[] }>(
        `/api/runs/${runId}/agents/${sessionId}/interview`,
        { method: "POST", body: JSON.stringify({ question: q }) }
      );
      setMessages((prev) => [...prev, { q, a: res.answer, cited: res.cited_step_indices || [] }]);
    } finally {
      setAsking(false);
    }
  };

  const step = data?.steps[selectedStep];
  const imgSha = showSom ? step?.som_screenshot_sha256 || step?.screenshot_sha256 : step?.screenshot_sha256;

  return (
    <AppShell
      title={`Agent replay — ${data?.persona.name || ""}`}
      actions={
        <Link href={`/runs/${runId}/live`} className="rounded border border-[var(--border-subtle)] px-3 py-1.5 text-xs">
          Back to control center
        </Link>
      }
    >
      {!data ? (
        <div className="obs-panel p-8 text-sm text-[var(--text-secondary)]">Loading synchronized session trace...</div>
      ) : (
        <div className="space-y-6">
          {/* Session Metadata & Artifact Downloads */}
          <div className="obs-panel flex flex-wrap items-center justify-between gap-4 p-4 text-xs">
            <div className="space-y-1">
              <div className="font-medium text-[var(--text-primary)]">{data.persona.name}</div>
              <div className="text-[var(--text-secondary)]">{data.persona.narrative.background}</div>
              <div className="font-mono text-[11px] text-[var(--text-muted)]">
                Status: {data.session.status} | Verified: {String(data.session.outcome_verified)} | Modeled KLM:{" "}
                {(data.session.modeled_human_ms / 1000).toFixed(1)}s | Measured App Latency:{" "}
                {(data.session.measured_latency_ms / 1000).toFixed(1)}s
              </div>
            </div>
            <div className="flex flex-wrap gap-2">
              {data.session.trace_artifact_sha256 && (
                <a
                  href={`/api/runs/${runId}/artifacts/${data.session.trace_artifact_sha256}`}
                  download="playwright-trace.zip"
                  className="inline-flex items-center gap-1 rounded border border-[var(--border-strong)] px-2.5 py-1.5 font-mono text-xs"
                >
                  <Download className="h-3.5 w-3.5" /> Trace .zip
                </a>
              )}
              {data.session.har_artifact_sha256 && (
                <a
                  href={`/api/runs/${runId}/artifacts/${data.session.har_artifact_sha256}`}
                  download="redacted-session.har"
                  className="inline-flex items-center gap-1 rounded border border-[var(--border-strong)] px-2.5 py-1.5 font-mono text-xs"
                >
                  <Download className="h-3.5 w-3.5" /> Redacted HAR
                </a>
              )}
              {data.session.video_artifact_sha256 && (
                <a
                  href={`/api/runs/${runId}/artifacts/${data.session.video_artifact_sha256}`}
                  download="session.webm"
                  className="inline-flex items-center gap-1 rounded border border-[var(--border-strong)] px-2.5 py-1.5 font-mono text-xs"
                >
                  <Download className="h-3.5 w-3.5" /> Video .webm
                </a>
              )}
            </div>
          </div>

          <div className="grid gap-6 lg:grid-cols-12">
            {/* Step Timeline Scrubber */}
            <div className="obs-panel p-4 lg:col-span-4">
              <h2 className="mb-3 text-sm font-semibold">Recorded steps ({data.steps.length})</h2>
              <div className="max-h-[480px] space-y-1.5 overflow-y-auto">
                {data.steps.map((s, idx) => (
                  <button
                    key={s.step_index}
                    type="button"
                    onClick={() => setSelectedStep(idx)}
                    className={`w-full rounded border p-2.5 text-left text-xs ${
                      idx === selectedStep
                        ? "border-[var(--accent)] bg-[var(--bg-elevated)]"
                        : "border-[var(--border-subtle)] bg-[var(--bg-canvas)] hover:bg-[var(--bg-elevated)]/50"
                    }`}
                  >
                    <div className="flex justify-between font-mono text-[11px]">
                      <span>#{s.step_index} {s.action_type}</span>
                      <span>frust {s.frustration_after.toFixed(2)}</span>
                    </div>
                    <div className="mt-1 truncate text-[11px] text-[var(--text-secondary)]">
                      {s.think_aloud || s.url}
                    </div>
                  </button>
                ))}
              </div>
            </div>

            {/* Synchronized Viewport + Policy + Locator Inspector */}
            <div className="obs-panel space-y-4 p-4 lg:col-span-8">
              <div className="flex items-center justify-between">
                <h2 className="text-sm font-semibold">
                  Step #{step?.step_index ?? "—"} synchronized viewport
                </h2>
                <label className="inline-flex items-center gap-1.5 font-mono text-xs text-[var(--text-secondary)]">
                  <input
                    type="checkbox"
                    checked={showSom}
                    onChange={(e) => setShowSom(e.target.checked)}
                    className="accent-[var(--accent)]"
                  />
                  Set-of-Mark overlay
                </label>
              </div>

              {imgSha ? (
                <img
                  src={`/api/runs/${runId}/artifacts/${imgSha}`}
                  alt={`Step ${step?.step_index} screenshot`}
                  className="max-h-[360px] w-full rounded border border-[var(--border-subtle)] bg-[var(--bg-canvas)] object-contain"
                />
              ) : (
                <div className="flex h-48 items-center justify-center rounded border border-dashed border-[var(--border-subtle)] text-xs text-[var(--text-muted)]">
                  No authorized screenshot is available for this step.
                </div>
              )}

              {step && (
                <div className="grid gap-3 text-xs sm:grid-cols-2">
                  <div className="obs-subpanel p-3">
                    <div className="font-medium text-[var(--text-primary)]">Recorded think-aloud (synthetic)</div>
                    <p className="mt-1 text-[var(--text-secondary)]">{step.think_aloud}</p>
                  </div>
                  <div className="obs-subpanel p-3 font-mono text-[11px]">
                    <div>Policy: {step.policy_decision.allowed ? "ALLOW" : "DENY"} ({step.policy_decision.risk})</div>
                    <div className="mt-1 text-[var(--text-secondary)]">KLM: {step.klm_ms}ms | App latency: {step.page_latency_ms}ms</div>
                    <div className="mt-1 truncate text-[var(--text-muted)]">URL: {step.url}</div>
                  </div>
                </div>
              )}
            </div>
          </div>

          {data.interview_available ? (
          <section className="obs-panel p-5">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <MessageSquare className="h-4 w-4 text-[var(--accent)]" />
                <h2 className="text-sm font-semibold">Interview this persona (trace-grounded)</h2>
              </div>
              <ProvenanceBadge provenance="synthetic_behavioral" />
            </div>
            <p className="mt-1 text-xs text-[var(--text-secondary)]">
              Responses are constrained strictly to this session&apos;s recorded episodic memory and step trace.
            </p>
            <div className="mt-4 space-y-3">
              {messages.map((m, i) => (
                <div key={i} className="space-y-1.5 text-xs">
                  <div className="font-medium text-[var(--text-primary)]">You: {m.q}</div>
                  <div className="obs-subpanel p-3 text-[var(--text-secondary)]">
                    <p>{m.a}</p>
                    {m.cited.length > 0 && (
                      <div className="mt-1.5 font-mono text-[11px] text-[var(--accent)]">
                        Cited steps: {m.cited.map((c) => `#${c}`).join(", ")}
                      </div>
                    )}
                  </div>
                </div>
              ))}
            </div>
            <form onSubmit={handleInterview} className="mt-4 flex gap-2">
              <input
                value={question}
                onChange={(e) => setQuestion(e.target.value)}
                placeholder="Ask why this persona hesitated, backtracked, or abandoned..."
                className="flex-1 rounded border border-[var(--border-strong)] bg-[var(--bg-canvas)] px-3 py-2 text-xs"
              />
              <button
                type="submit"
                disabled={asking}
                className="inline-flex items-center gap-1.5 rounded bg-[var(--accent)] px-4 py-2 text-xs font-medium text-[var(--accent-foreground)]"
              >
                <Send className="h-3.5 w-3.5" />
                {asking ? "Querying..." : "Ask"}
              </button>
            </form>
          </section>
          ) : <p>Persona interviews are unavailable without a funded interview allowance.</p>}
        </div>
      )}
    </AppShell>
  );
}
