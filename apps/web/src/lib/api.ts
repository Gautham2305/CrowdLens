export class ApiError extends Error {
  status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

export async function apiFetch<T = unknown>(path: string, init?: RequestInit): Promise<T> {
  let res: Response;
  try {
    res = await fetch(path, {
      ...init,
      credentials: "include",
      headers: {
        ...(init?.body instanceof FormData ? {} : { "Content-Type": "application/json" }),
        ...(init?.headers || {}),
      },
    });
  } catch (error) {
    if (error instanceof DOMException && error.name === "AbortError") throw error;
    throw new ApiError(0, "The server could not be reached. Check your connection and try again.");
  }
  if (!res.ok) {
    let msg = res.status >= 500 ? "Something went wrong on our side. Try again in a moment." : `Request failed (${res.status})`;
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

export const post = <T = unknown>(path: string, body?: unknown) =>
  apiFetch<T>(path, { method: "POST", body: body === undefined ? undefined : JSON.stringify(body) });

export const messageOf = (error: unknown) =>
  error instanceof Error && error.message ? error.message : "Something went wrong. Try again.";
