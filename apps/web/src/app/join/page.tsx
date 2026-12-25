"use client";

import React, { useEffect, useState } from "react";
import { BrandMark } from "@/components/BrandMark";
import { Button, ButtonLink, Loading, Notice, Outcome, Panel } from "@/components/ui";
import { post } from "@/lib/api";
import { useAction } from "@/lib/hooks";
import { useSession } from "@/lib/session";

const KEPT = "crowdlens-invitation";

export default function JoinPage() {
  const { status, me } = useSession();
  const [token, setToken] = useState<string | null>(null);
  const action = useAction();

  useEffect(() => {
    document.title = "Join a workspace · CrowdLens";
    // Keep the secret through the sign-in, and out of the address bar and the browser history.
    const given = window.location.hash.slice(1);
    if (given) {
      sessionStorage.setItem(KEPT, given);
      window.history.replaceState(null, "", window.location.pathname);
    }
    // eslint-disable-next-line react-hooks/set-state-in-effect -- the invitation is known only in the browser
    setToken(given || sessionStorage.getItem(KEPT) || "");
  }, []);

  const join = () => action.run("join", async () => {
    await post("/api/team/join", { token });
    sessionStorage.removeItem(KEPT);
    // eslint-disable-next-line @next/next/no-location-assign-relative-destination -- the session now belongs to another workspace
    window.location.assign("/dashboard");
  });

  return (
    <main className="flex min-h-screen items-center justify-center bg-[var(--bg-canvas)] px-4 text-[var(--text-primary)]">
      <Panel className="w-full max-w-md">
        <BrandMark />
        <h1 className="mt-6 text-2xl font-semibold">Join a workspace</h1>
        {token === null || status === "loading" ? <div className="mt-4"><Loading rows={1} /></div> : !token ? (
          <Notice tone="warn" className="mt-4">This address has no invitation in it. Open the complete link that you received.</Notice>
        ) : me ? (
          <>
            <p className="mb-6 mt-2 text-sm text-[var(--text-secondary)]">
              You are signed in as <strong className="break-all">{me.user.email}</strong>. The invitation must be for this address. Your own workspace stays as it is.
            </p>
            <Button variant="primary" className="w-full" busy={!!action.busy} onClick={join}>Join</Button>
          </>
        ) : (
          <>
            <p className="mb-6 mt-2 text-sm text-[var(--text-secondary)]">Sign in with the address that was invited. You come back here to join.</p>
            <ButtonLink variant="primary" className="w-full" href="/login?next=%2Fjoin">Sign in</ButtonLink>
          </>
        )}
        <Outcome of={action} />
      </Panel>
    </main>
  );
}
