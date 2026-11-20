"use client";

import React, { useEffect, useState } from "react";
import { useRouter } from "next/navigation";
import { AlertTriangle, Save, Trash2 } from "lucide-react";
import { AppShell } from "@/components/AppShell";
import { apiFetch, AuthMe } from "@/lib/api";

export default function WorkspaceSettingsPage() {
  const router = useRouter();
  const [me, setMe] = useState<AuthMe | null>(null);
  const [retentionDays, setRetentionDays] = useState(30);
  const [confirmDelete, setConfirmDelete] = useState("");
  const [saving, setSaving] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [message, setMessage] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    apiFetch<AuthMe>("/api/auth/me")
      .then((d) => {
        setMe(d);
        setRetentionDays(d.organization.retention_days);
      })
      .catch((e: Error) => setError(e.message));
  }, []);

  const handleSaveRetention = async (e: React.FormEvent) => {
    e.preventDefault();
    setSaving(true);
    setError(null);
    setMessage(null);
    try {
      const res = await apiFetch<{ retention_days: number }>("/api/settings/organization", {
        method: "PATCH",
        body: JSON.stringify({ retention_days: retentionDays }),
      });
      setRetentionDays(res.retention_days);
      setMessage(`Evidence retention updated to ${res.retention_days} days.`);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to save workspace settings.");
    } finally {
      setSaving(false);
    }
  };

  const handleDeleteAccount = async () => {
    if (confirmDelete.trim().toUpperCase() !== "DELETE") {
      setError('Type "DELETE" to confirm permanent GDPR account and workspace erasure.');
      return;
    }
    setDeleting(true);
    setError(null);
    try {
      await apiFetch("/api/auth/account", { method: "DELETE" });
      router.push("/login");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to delete account.");
      setDeleting(false);
    }
  };

  return (
    <AppShell title="Workspace settings & data governance">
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

      <div className="max-w-2xl space-y-6">
        {/* Retention Settings */}
        <section className="rounded border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-5">
          <h2 className="text-sm font-semibold text-[var(--text-primary)]">
            Evidence & artifact retention
          </h2>
          <p className="mt-1 text-xs text-[var(--text-secondary)]">
            Screenshots, HAR traces, videos, and Playwright trace zips are automatically purged after the retention period.
          </p>

          <form onSubmit={handleSaveRetention} className="mt-4 flex flex-wrap items-end gap-3">
            <div>
              <label
                htmlFor="retention-days"
                className="mb-1 block text-xs font-medium text-[var(--text-secondary)]"
              >
                Retention window (7 to 365 days)
              </label>
              <input
                id="retention-days"
                type="number"
                min={7}
                max={365}
                value={retentionDays}
                onChange={(e) => setRetentionDays(Number(e.target.value))}
                className="w-40 rounded border border-[var(--border-subtle)] bg-[var(--bg-canvas)] px-3 py-2 font-mono text-sm text-[var(--text-primary)]"
              />
            </div>
            <button
              type="submit"
              disabled={saving}
              className="inline-flex items-center gap-1.5 rounded bg-[var(--accent)] px-4 py-2 text-xs font-medium text-[var(--accent-foreground)] hover:opacity-95 disabled:opacity-60"
            >
              <Save className="h-3.5 w-3.5" />
              {saving ? "Saving..." : "Save retention policy"}
            </button>
          </form>

          {me && (
            <div className="mt-4 border-t border-[var(--border-subtle)] pt-3 font-mono text-xs text-[var(--text-muted)]">
              Workspace: {me.organization.name} ({me.organization.slug}) · Authenticated as{" "}
              {me.user.email}
            </div>
          )}
        </section>

        {/* GDPR Account Deletion */}
        <section className="rounded border border-[var(--prov-reproduced)]/40 bg-[var(--bg-surface)] p-5">
          <div className="flex items-center gap-2 text-[var(--prov-reproduced)]">
            <AlertTriangle className="h-4 w-4" />
            <h2 className="text-sm font-semibold">Permanent GDPR account & data erasure</h2>
          </div>
          <p className="mt-2 text-xs text-[var(--text-secondary)]">
            Permanently deletes your user profile, sessions, encrypted target credentials, and owned workspace records. This action cannot be undone.
          </p>

          <div className="mt-4 flex flex-wrap items-center gap-3">
            <input
              type="text"
              value={confirmDelete}
              onChange={(e) => setConfirmDelete(e.target.value)}
              placeholder='Type "DELETE" to confirm'
              aria-label="Confirm permanent deletion"
              className="w-56 rounded border border-rose-500/40 bg-[var(--bg-canvas)] px-3 py-2 font-mono text-xs text-[var(--text-primary)]"
            />
            <button
              type="button"
              disabled={deleting}
              onClick={handleDeleteAccount}
              className="inline-flex items-center gap-1.5 rounded bg-rose-600 px-4 py-2 text-xs font-medium text-white hover:bg-rose-500 disabled:opacity-60"
            >
              <Trash2 className="h-3.5 w-3.5" />
              {deleting ? "Deleting..." : "Delete account permanently"}
            </button>
          </div>
        </section>
      </div>
    </AppShell>
  );
}
