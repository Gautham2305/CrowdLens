import { NextResponse, type NextRequest } from "next/server";

/**
 * Every page gets its own script nonce, so markup that reaches a page from an audited site can never run.
 * Styles stay inline-friendly: charts and progress bars set them, and a style cannot start a script.
 */
const FRAMED_BY_WHOP = /^\/whop(\/|$)/;

export function policy(path: string, nonce: string, development: boolean): string {
  return [
    "default-src 'none'",
    `script-src 'self' 'nonce-${nonce}' 'strict-dynamic'${development ? " 'unsafe-eval'" : ""}`,
    "style-src 'self' 'unsafe-inline'",
    "img-src 'self' data: blob:",
    "font-src 'self'",
    `connect-src 'self'${development ? " ws:" : ""}`,
    "manifest-src 'self'",
    "base-uri 'none'",
    "form-action 'self'",
    `frame-ancestors ${FRAMED_BY_WHOP.test(path) ? "https://whop.com https://*.whop.com" : "'none'"}`,
  ].join("; ");
}

export function proxy(request: NextRequest) {
  const nonce = btoa(crypto.randomUUID());
  const path = request.nextUrl.pathname;
  const csp = policy(path, nonce, process.env.NODE_ENV === "development");
  const headers = new Headers(request.headers);
  // Next.js reads the nonce from here and puts it on the scripts that it writes.
  headers.set("Content-Security-Policy", csp);
  const response = NextResponse.next({ request: { headers } });
  response.headers.set("Content-Security-Policy", csp);
  response.headers.set("X-Content-Type-Options", "nosniff");
  response.headers.set("Referrer-Policy", "strict-origin-when-cross-origin");
  response.headers.set("Permissions-Policy", "camera=(), geolocation=(), microphone=()");
  // Older browsers know only this header, and it cannot name an allowed site.
  if (!FRAMED_BY_WHOP.test(path)) response.headers.set("X-Frame-Options", "DENY");
  return response;
}

export const config = {
  matcher: ["/((?!api/|_next/static|_next/image|favicon.ico).*)"],
};
