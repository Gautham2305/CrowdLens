"use client";

import React, { useEffect, useState } from "react";
import Link from "next/link";
import { BrandMark } from "@/components/AppShell";
import { apiFetch } from "@/lib/api";

interface ProviderStatus {
  google_configured: boolean;
  whop_oauth_configured: boolean;
  test_session_enabled: boolean;
}

export default function LoginPage() {
  const [status, setStatus] = useState<ProviderStatus | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    apiFetch<ProviderStatus>("/api/auth/providers")
      .then(setStatus)
      .catch(() => setStatus(null));
  }, []);

  const startGoogle = async () => {
    setError(null);
    setBusy(true);
    try {
      const res = await apiFetch<{ authorize_url: string }>("/api/auth/google/start?redirect_to=/dashboard");
      window.location.href = res.authorize_url;
    } catch (e) {
      setError(e instanceof Error ? e.message : "Could not initiate Google sign-in.");
      setBusy(false);
    }
  };

  return (
    <div className="flex min-h-screen flex-col items-center justify-center bg-[var(--bg-canvas)] px-4 text-[var(--text-primary)]">
      <div className="obs-panel w-full max-w-md p-7">
        <Link href="/" className="inline-block no-underline">
          <BrandMark />
        </Link>
        <h1 className="mt-6 text-2xl font-semibold">Sign in to CrowdLens</h1>
        <p className="mt-2 text-sm text-[var(--text-secondary)]">
          Use your Google account to manage verified environments, autonomous 20-agent simulations,
          and Whop subscriptions.
        </p>

        <button
          type="button"
          onClick={startGoogle}
          disabled={busy}
          className="mt-6 flex w-full items-center justify-center gap-2.5 rounded bg-[var(--accent)] px-4 py-2.5 text-sm font-medium text-[var(--accent-foreground)] hover:bg-[var(--accent-hover)] disabled:opacity-60"
        >
          <span>{busy ? "Redirecting to Google..." : "Continue with Google"}</span>
        </button>

        {status && !status.google_configured && (
          <div className="mt-4 rounded border border-[var(--prov-observed)] bg-[var(--bg-elevated)] p-3 text-xs text-[var(--text-secondary)]">
            <strong className="text-[var(--text-primary)]">Local OAuth setup required:</strong>{" "}
            Configure <code className="font-mono">GOOGLE_CLIENT_ID</code> and{" "}
            <code className="font-mono">GOOGLE_CLIENT_SECRET</code> in <code className="font-mono">.env</code>{" "}
            with callback <code className="font-mono">http://localhost:3000/api/auth/google/callback</code>.
          </div>
        )}

        {error && (
          <p role="alert" className="mt-3 text-xs text-[var(--prov-reproduced)]">
            {error}
          </p>
        )}

        <div className="mt-6 border-t border-[var(--border-subtle)] pt-4 text-xs text-[var(--text-muted)]">
          Launching from Whop Marketplace? Sign in with Google once, then link your Whop account
          under <Link href="/settings/billing" className="underline">Billing &amp; credits</Link>.
        </div>
      </div>
    </div>
  );
}
