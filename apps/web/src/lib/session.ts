"use client";

import { useEffect, useSyncExternalStore } from "react";
import { ApiError, apiFetch } from "@/lib/api";

export interface AuthMe {
  user: { id: string; email: string; name: string; avatar_url: string | null; role: string };
  organization: {
    id: string;
    name: string;
    slug: string;
    plan_slug: string;
    credit_balance: number;
    spendable_credits?: number;
    credit_debt?: number;
    dispute_hold?: boolean;
    reserved_credits: number;
    retention_days: number;
    model_processing?: boolean;
    evidence_pictures?: boolean;
  };
  membership_role: string;
  capabilities?: string[];
  workspaces?: { id: string; name: string; role: string }[];
}

type Session = { status: "loading" | "ready" | "anonymous" | "error"; me: AuthMe | null };

const LOADING: Session = { status: "loading", me: null };
let session: Session = LOADING;
let request: Promise<void> | null = null;
const listeners = new Set<() => void>();

function publish(next: Session) {
  session = next;
  listeners.forEach((listener) => listener());
}

/** Read the signed-in person again, for example after a balance changed. */
export function refreshSession(): Promise<void> {
  request ??= apiFetch<AuthMe>("/api/auth/me")
    .then((me) => publish({ status: "ready", me }))
    .catch((error) => publish(error instanceof ApiError && error.status === 401
      ? { status: "anonymous", me: null } : { status: session.me ? "ready" : "error", me: session.me }))
    .finally(() => { request = null; });
  return request;
}

export function forgetSession() {
  publish({ status: "anonymous", me: null });
}

export function useSession() {
  const current = useSyncExternalStore(
    (listener) => { listeners.add(listener); return () => { listeners.delete(listener); }; },
    () => session, () => LOADING,
  );
  useEffect(() => { if (session.status !== "ready") void refreshSession(); }, []);
  // The server decides. This only avoids offering what it would refuse.
  const can = (capability: string) => current.me?.capabilities?.includes(capability) ?? false;
  return { ...current, can };
}
