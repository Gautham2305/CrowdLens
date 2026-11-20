"use client";

import React, { useEffect, useState } from "react";
import { useParams } from "next/navigation";
import { CheckCircle2 } from "lucide-react";
import { BrandMark } from "@/components/AppShell";
import { ProvenanceBadge } from "@/components/ProvenanceBadge";
import { apiFetch } from "@/lib/api";

interface CompanionTask {
  task_title: string;
  task_instructions: string;
  submissions_count: number;
}

export default function HumanCompanionSubmissionPage() {
  const params = useParams<{ token: string }>();
  const token = params?.token || "";
  const [task, setTask] = useState<CompanionTask | null>(null);
  const [participantLabel, setParticipantLabel] = useState("");
  const [completed, setCompleted] = useState(true);
  const [durationSeconds, setDurationSeconds] = useState(60);
  const [stuckUrl, setStuckUrl] = useState("");
  const [notes, setNotes] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [submitted, setSubmitted] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!token) return;
    apiFetch<CompanionTask>(`/api/public/companion/${token}`)
      .then(setTask)
      .catch((e: Error) => setError(e.message));
  }, [token]);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setSubmitting(true);
    setError(null);
    try {
      await apiFetch(`/api/public/companion/${token}/submit`, {
        method: "POST",
        body: JSON.stringify({
          participant_label: participantLabel.trim() || "Volunteer",
          completed,
          duration_seconds: durationSeconds,
          stuck_step_url: stuckUrl.trim() || null,
          notes: notes.trim(),
        }),
      });
      setSubmitted(true);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to record submission.");
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="min-h-screen bg-[var(--bg-canvas)] text-[var(--text-primary)]">
      <header className="border-b border-[var(--border-subtle)] bg-[var(--bg-surface)] px-6 py-4">
        <div className="mx-auto flex max-w-2xl items-center justify-between">
          <BrandMark />
          <ProvenanceBadge provenance="human_validated" />
        </div>
      </header>

      <main className="mx-auto max-w-2xl px-6 py-10">
        {error && (
          <div className="mb-4 rounded border border-rose-500/40 bg-rose-500/10 p-3 text-sm text-rose-300">
            {error}
          </div>
        )}

        {submitted ? (
          <div className="rounded border border-emerald-500/40 bg-emerald-500/10 p-6">
            <div className="flex items-center gap-2 text-emerald-400">
              <CheckCircle2 className="h-5 w-5" />
              <h1 className="text-base font-semibold">Human validation recorded</h1>
            </div>
            <p className="mt-2 text-sm text-[var(--text-secondary)]">
              Thank you. Your response is tagged as consenting Human Validated evidence and kept strictly separate from synthetic AI agent observations.
            </p>
          </div>
        ) : task ? (
          <div className="rounded border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-6">
            <h1 className="text-lg font-semibold text-[var(--text-primary)]">{task.task_title}</h1>
            <p className="mt-2 text-sm text-[var(--text-secondary)]">{task.task_instructions}</p>
            <p className="mt-2 font-mono text-xs text-[var(--text-muted)]">
              {task.submissions_count} participant submissions recorded so far
            </p>

            <form onSubmit={handleSubmit} className="mt-6 space-y-4">
              <div>
                <label
                  htmlFor="participant-label"
                  className="mb-1 block text-xs font-medium text-[var(--text-secondary)]"
                >
                  Participant label (alias or role)
                </label>
                <input
                  id="participant-label"
                  type="text"
                  required
                  value={participantLabel}
                  onChange={(e) => setParticipantLabel(e.target.value)}
                  placeholder="e.g., First-time buyer (mobile Safari)"
                  className="w-full rounded border border-[var(--border-subtle)] bg-[var(--bg-canvas)] px-3 py-2 text-sm text-[var(--text-primary)]"
                />
              </div>

              <div className="grid gap-4 sm:grid-cols-2">
                <div>
                  <label
                    htmlFor="completed-select"
                    className="mb-1 block text-xs font-medium text-[var(--text-secondary)]"
                  >
                    Did you complete the task?
                  </label>
                  <select
                    id="completed-select"
                    value={completed ? "yes" : "no"}
                    onChange={(e) => setCompleted(e.target.value === "yes")}
                    className="w-full rounded border border-[var(--border-subtle)] bg-[var(--bg-canvas)] px-3 py-2 text-sm text-[var(--text-primary)]"
                  >
                    <option value="yes">Yes, completed cleanly</option>
                    <option value="no">No, blocked or abandoned</option>
                  </select>
                </div>
                <div>
                  <label
                    htmlFor="duration-sec"
                    className="mb-1 block text-xs font-medium text-[var(--text-secondary)]"
                  >
                    Approximate duration (seconds)
                  </label>
                  <input
                    id="duration-sec"
                    type="number"
                    min={1}
                    max={3600}
                    value={durationSeconds}
                    onChange={(e) => setDurationSeconds(Number(e.target.value))}
                    className="w-full rounded border border-[var(--border-subtle)] bg-[var(--bg-canvas)] px-3 py-2 font-mono text-sm text-[var(--text-primary)]"
                  />
                </div>
              </div>

              <div>
                <label
                  htmlFor="stuck-url"
                  className="mb-1 block text-xs font-medium text-[var(--text-secondary)]"
                >
                  URL where you got stuck or hesitated (optional)
                </label>
                <input
                  id="stuck-url"
                  type="url"
                  value={stuckUrl}
                  onChange={(e) => setStuckUrl(e.target.value)}
                  placeholder="https://..."
                  className="w-full rounded border border-[var(--border-subtle)] bg-[var(--bg-canvas)] px-3 py-2 font-mono text-xs text-[var(--text-primary)]"
                />
              </div>

              <div>
                <label
                  htmlFor="notes"
                  className="mb-1 block text-xs font-medium text-[var(--text-secondary)]"
                >
                  Qualitative observations
                </label>
                <textarea
                  id="notes"
                  rows={4}
                  value={notes}
                  onChange={(e) => setNotes(e.target.value)}
                  placeholder="Describe any confusing labels, layout overlaps, or broken controls..."
                  className="w-full rounded border border-[var(--border-subtle)] bg-[var(--bg-canvas)] p-3 text-sm text-[var(--text-primary)]"
                />
              </div>

              <button
                type="submit"
                disabled={submitting}
                className="rounded bg-[var(--accent)] px-5 py-2 text-sm font-medium text-[var(--accent-foreground)] hover:opacity-95 disabled:opacity-60"
              >
                {submitting ? "Submitting..." : "Submit validation observation"}
              </button>
            </form>
          </div>
        ) : (
          <div className="rounded border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-6 text-sm text-[var(--text-muted)]">
            Loading validation task...
          </div>
        )}
      </main>
    </div>
  );
}
