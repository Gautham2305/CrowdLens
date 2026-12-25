import Link from "next/link";

export const metadata = { title: "CrowdLens on Whop" };

/** Whop shows this page inside its own site. Browsers keep sign-in cookies out of such frames, so work starts in a tab. */
export default function WhopEntry() {
  return (
    <main className="mx-auto flex min-h-screen max-w-lg flex-col justify-center gap-4 p-6">
      <h1 className="text-2xl font-semibold">CrowdLens</h1>
      <p className="text-[var(--text-secondary)]">
        Audits run in their own tab, because your browser keeps your sign-in private from other sites. Sign in with the
        Google account that you linked to your Whop purchase.
      </p>
      <Link href="/dashboard" target="_blank" rel="noopener" className="btn btn-primary self-start">
        Open CrowdLens
      </Link>
    </main>
  );
}
