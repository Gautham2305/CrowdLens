"use client";

import React, { useEffect, useState } from "react";
import Link from "next/link";
import { BrandMark } from "@/components/BrandMark";
import { Button, Notice, Outcome, Panel } from "@/components/ui";
import { apiFetch } from "@/lib/api";
import { useAction, useResource } from "@/lib/hooks";

export default function LoginPage() {
  const providers = useResource<{ google_configured: boolean }>("/api/auth/providers");
  const [failed, setFailed] = useState(false);
  const action = useAction();

  useEffect(() => {
    document.title = "Sign in · CrowdLens";
    // eslint-disable-next-line react-hooks/set-state-in-effect -- the address is known only in the browser
    setFailed(new URLSearchParams(window.location.search).has("error"));
  }, []);

  const start = () => action.run("google", async () => {
    // The server accepts only a path of this site as the place to return to.
    const next = new URLSearchParams(window.location.search).get("next") || "/dashboard";
    const { authorize_url: url } = await apiFetch<{ authorize_url: string }>(`/api/auth/google/start?redirect_to=${encodeURIComponent(next)}`);
    window.location.assign(url);
  });

  return (
    <main className="flex min-h-screen items-center justify-center bg-[var(--bg-canvas)] px-4 text-[var(--text-primary)]">
      <Panel className="w-full max-w-md">
        <Link href="/" className="inline-block"><BrandMark /></Link>
        <h1 className="mt-6 text-2xl font-semibold">Sign in to CrowdLens</h1>
        <p className="mb-6 mt-2 text-sm text-[var(--text-secondary)]">Your first sign-in creates your workspace.</p>
        {failed && !action.error && <Notice tone="bad" className="mb-4">The sign-in did not finish. Try again.</Notice>}
        <Button variant="primary" className="w-full" busy={!!action.busy} disabled={providers.data?.google_configured === false} onClick={start}>
          {action.busy ? "Opening Google…" : "Continue with Google"}
        </Button>
        {providers.data?.google_configured === false && <Notice tone="warn" className="mt-3">Sign-in is not set up on this server.</Notice>}
        <Outcome of={action} />
        <p className="mt-6 border-t border-[var(--border-subtle)] pt-4 text-xs text-[var(--text-muted)]">
          Did you buy on Whop? Sign in here first, then link your Whop account under Billing and credits. By signing in you accept
          the <Link className="link" href="/legal/terms">terms</Link> and the <Link className="link" href="/legal/privacy">privacy policy</Link>.
        </p>
      </Panel>
    </main>
  );
}
