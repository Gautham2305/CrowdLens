"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { apiFetch, ApiError, messageOf } from "@/lib/api";

/** One GET. A newer request always wins, and a refresh keeps the last good answer on screen. */
export function useResource<T>(path: string | null) {
  const [state, setState] = useState<{ path: string | null; data: T | null; error: string | null; status: number | null }>(
    { path, data: null, error: null, status: null });
  const latest = useRef(0);

  const load = useCallback(async () => {
    const ticket = ++latest.current;
    if (!path) return;
    try {
      const data = await apiFetch<T>(path);
      if (ticket === latest.current) setState({ path, data, error: null, status: 200 });
    } catch (error) {
      if (ticket === latest.current) {
        setState((old) => ({ path, data: old.path === path ? old.data : null, error: messageOf(error),
          status: error instanceof ApiError ? error.status : 0 }));
      }
    }
  }, [path]);

  useEffect(() => {
    void load();
    const tickets = latest;
    return () => { tickets.current++; };
  }, [load]);

  const current = state.path === path ? state : { data: null, error: null, status: null };
  return { ...current, loading: !!path && !current.data && !current.error, reload: load };
}

/** Every change the user makes: one at a time, with a visible failure and a visible result. */
export function useAction() {
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const running = useRef(false);

  const run = useCallback(async (name: string, work: () => Promise<string | void>): Promise<boolean> => {
    if (running.current) return false;
    running.current = true;
    setBusy(name);
    setError(null);
    setNotice(null);
    try {
      setNotice((await work()) || null);
      return true;
    } catch (failure) {
      setError(messageOf(failure));
      return false;
    } finally {
      running.current = false;
      setBusy(null);
    }
  }, []);

  return { busy, error, notice, run, clear: useCallback(() => { setError(null); setNotice(null); }, []) };
}
