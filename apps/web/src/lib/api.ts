export interface AuthMe {
  user: { id: string; email: string; name: string; avatar_url: string | null; role: string };
  organization: {
    id: string;
    name: string;
    slug: string;
    plan_slug: string;
    credit_balance: number;
    spendable_credits?: number;
    dispute_hold?: boolean;
    reserved_credits: number;
    retention_days: number;
  };
  membership_role: string;
}

export class ApiError extends Error {
  status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

export async function apiFetch<T = unknown>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(path, {
    ...init,
    credentials: "include",
    headers: {
      ...(init?.body instanceof FormData ? {} : { "Content-Type": "application/json" }),
      ...(init?.headers || {}),
    },
  });
  if (!res.ok) {
    let msg = `Request failed (${res.status})`;
    try {
      const data = await res.json();
      const reason = data.detail ?? data.message;
      if (typeof reason === "string" && reason.length <= 500) msg = reason;
      else if (Array.isArray(reason)) msg = "Check the submitted fields and try again.";
    } catch {
      // Do not expose the upstream response body or consume it twice.
    }
    throw new ApiError(res.status, msg);
  }
  const text = await res.text();
  return text ? (JSON.parse(text) as T) : ({} as T);
}
