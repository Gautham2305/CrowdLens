"use client";

import React, { useState } from "react";
import { useRouter } from "next/navigation";
import { AppShell } from "@/components/AppShell";
import { apiFetch } from "@/lib/api";

export default function OnboardingPage() {
  const router = useRouter();
  const [name, setName] = useState("");
  const [url, setUrl] = useState("");
  const [description, setDescription] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setError(null);
    setBusy(true);
    try {
      const created = await apiFetch<{ id: string }>("/api/projects", {
        method: "POST",
        body: JSON.stringify({ name, primary_url: url, description }),
      });
      router.push(`/projects/${created.id}`);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to create project.");
    } finally {
      setBusy(false);
    }
  };

  return (
    <AppShell title="Create first project">
      <div className="obs-panel mx-auto max-w-xl p-6">
        <h2 className="text-lg font-semibold">Register your web application</h2>
        <p className="mt-1 text-sm text-[var(--text-secondary)]">
          New environments start in safe read-only Observe mode. Verify domain ownership on the next
          screen to unlock authenticated flows, sandbox payment testing, and authorized load tests.
        </p>
        <form onSubmit={handleSubmit} className="mt-6 space-y-4">
          <div>
            <label htmlFor="proj-name" className="block text-xs font-medium text-[var(--text-secondary)]">
              Project name
            </label>
            <input
              id="proj-name"
              required
              minLength={2}
              value={name}
              onChange={(e) => setName(e.target.value)}
              placeholder="Acme Web App"
              className="mt-1 w-full rounded border border-[var(--border-strong)] bg-[var(--bg-canvas)] px-3 py-2 text-sm"
            />
          </div>
          <div>
            <label htmlFor="proj-url" className="block text-xs font-medium text-[var(--text-secondary)]">
              Target URL
            </label>
            <input
              id="proj-url"
              type="url"
              required
              value={url}
              onChange={(e) => setUrl(e.target.value)}
              placeholder="https://staging.acme.com"
              className="mt-1 w-full rounded border border-[var(--border-strong)] bg-[var(--bg-canvas)] px-3 py-2 font-mono text-sm"
            />
          </div>
          <div>
            <label htmlFor="proj-desc" className="block text-xs font-medium text-[var(--text-secondary)]">
              Optional context
            </label>
            <textarea
              id="proj-desc"
              rows={3}
              value={description}
              onChange={(e) => setDescription(e.target.value)}
              placeholder="Brief notes on staging setup or priority workflows"
              className="mt-1 w-full rounded border border-[var(--border-strong)] bg-[var(--bg-canvas)] px-3 py-2 text-sm"
            />
          </div>
          {error && (
            <p role="alert" className="text-xs text-[var(--prov-reproduced)]">
              {error}
            </p>
          )}
          <button
            type="submit"
            disabled={busy}
            className="rounded bg-[var(--accent)] px-4 py-2 text-sm font-medium text-[var(--accent-foreground)] hover:bg-[var(--accent-hover)] disabled:opacity-60"
          >
            {busy ? "Creating project..." : "Create project"}
          </button>
        </form>
      </div>
    </AppShell>
  );
}
