import type { Metadata } from "next";
import Link from "next/link";
import { PublicFrame } from "@/components/PublicFrame";

export const metadata: Metadata = { title: "Help · CrowdLens", description: "How to set up a test, read the report and use the results." };

const FIRST = [
  ["Add your application", "Give the address where a visitor starts. A staging copy with test data is the best choice. CrowdLens must be able to reach it from the internet."],
  ["Prove that the site is yours", "Put a small file on the site, or add a DNS record. The project page gives you the content for both. Until then CrowdLens reads the first page only. The proof lasts 30 days."],
  ["Choose what may be read", "Most sites can allow everything and leave out a few parts, for example /admin. A read-only run opens pages and presses controls that load information. It never sends a form."],
  ["Start with a few personas", "Five personas show whether the setup is right. Each one costs one credit. Use 10 to 20 when you want to cover more of the application."],
  ["Read the report from the top", "It starts with the visitors who stopped. Confirmed defects come first in the list of findings."],
] as const;

const TOPICS = [
  ["What can personas do on a sandbox?", "If you confirm that an environment is a test copy, they can also submit forms and walk through a test checkout. Never confirm this for a site that real people use. A payment is tried only when CrowdLens can see that the checkout is in test mode."],
  ["How do I test pages behind a sign-in?", "Store a test account in the project. CrowdLens signs in once when a run starts, and all personas then see the site as this account. No language model receives the password. Single sign-on, one-time codes and robot checks are not supported."],
  ["What does a confirmed defect mean?", "A second check in fresh browsers, which did not know the first result, saw the same defect. “Not confirmed” means that it was seen once. Look at it yourself before you act."],
  ["Why did a persona stop although my site works?", "Look at the reason beside its name. “Our limit for this run was reached” and “Interrupted on our side” say nothing about your site. “Got stuck” or “Lost patience” do. Open the persona to see each step and what it was thinking."],
  ["What do I pay for?", "One credit for each persona that your application answered. Credits for the others come back when the run ends. If the whole run fails, all credits come back."],
  ["How large can a run be?", "Up to 20 personas with a subscription or a credit pack. Without either, up to 2."],
  ["How do I use the results in my own tools?", "Each report has a Playwright file with a test for the confirmed defects that a browser test can check. SARIF works with code scanning in GitHub, and JUnit works with most CI systems. The files of a damaged or failed run contain an error, so a build cannot turn green by mistake."],
  ["Can CrowdLens test on a schedule?", "Yes, with the Pro Team and Agency & Scale plans. Set it on the project page. A webhook can tell your own system when a run ends or finds something new."],
  ["What is kept, and for how long?", "Steps, findings and measurements are kept for 90 days unless the owner sets another period. Pictures of whole pages are never kept. Small pictures of defects are off until the owner allows them."],
  ["The run did not start or it failed", "The Progress page says why. The usual reasons are a site that does not answer, a robot check, a proof of ownership that has ended, or a test account that could not sign in."],
] as const;

export default function HelpPage() {
  return (
    <PublicFrame>
      <main className="mx-auto w-full max-w-6xl px-4 py-10 sm:px-6">
        <h1 className="text-4xl font-bold">Help</h1>
        <section className="mt-10">
          <h2 className="text-2xl font-bold">Your first run</h2>
          <ol className="mt-4 border-t-2 border-[var(--text-primary)]">
            {FIRST.map(([title, text], index) => (
              <li key={title} className="grid items-baseline gap-x-12 gap-y-1 border-b border-[var(--border-subtle)] py-5 md:grid-cols-[minmax(0,4fr)_minmax(0,8fr)]">
                <h3 className="text-lg font-bold">{index + 1}. {title}</h3><p className="max-w-[70ch] text-[var(--text-secondary)]">{text}</p>
              </li>
            ))}
          </ol>
          <Link href="/onboarding" className="btn btn-primary mt-6">Add a project</Link>
        </section>
        <section className="mt-16">
          <h2 className="text-2xl font-bold">Questions</h2>
          <div className="mt-4 border-t-2 border-[var(--text-primary)]">
            {TOPICS.map(([title, text]) => (
              <details key={title} className="border-b border-[var(--border-subtle)] py-4">
                <summary className="cursor-pointer text-lg font-bold">{title}</summary>
                <p className="mt-2 max-w-[70ch] text-[var(--text-secondary)]">{text}</p>
              </details>
            ))}
          </div>
        </section>
      </main>
    </PublicFrame>
  );
}
