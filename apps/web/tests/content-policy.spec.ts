import { expect, test, type Page } from "@playwright/test";

test.use({ launchOptions: { executablePath: process.env.E2E_CHROMIUM_EXECUTABLE }, trace: "off", screenshot: "off" });

const run = "policy-run";
const attack = `<img src=x onerror="window.__ran='title'"><script>window.__ran='title'</script>`;

async function api(page: Page, baseURL: string) {
  await page.route("**/*", (route) => {
    const url = new URL(route.request().url());
    if (url.origin !== baseURL) return route.abort();
    if (url.pathname === "/api/auth/me") return route.fulfill({ json: {
      user: { id: "user", email: "reader@example.test", name: attack, role: "user" },
      organization: { id: "org", name: attack, credit_balance: 20, reserved_credits: 0 }, membership_role: "owner",
    } });
    if (url.pathname === `/api/runs/${run}`) return route.fulfill({ json: {
      id: run, status: "completed", summary: {}, personas: [], sessions: [], findings: [{
        id: "hostile", cluster_id: "c", category: "functional", engine: "functional", title: attack, summary: attack,
        provenance: "observed", severity: "medium", severity_breakdown: {}, confidence: 0.9, reproduction: null,
        evidence_refs: [], metrics: {}, affected: {}, standards: [], recommendation: { summary: attack }, status: "open",
        regression_state: "new",
      }],
    } });
    return url.pathname.startsWith("/api/") ? route.fulfill({ status: 404, json: {} }) : route.continue();
  });
}

test("each page carries the policy for its route", async ({ request }) => {
  const seen = new Set<string>();
  for (const path of ["/", "/login", "/dashboard", `/runs/${run}/report`, "/companion/token", "/legal/privacy", "/missing", "/whopper"]) {
    const headers = (await request.get(path)).headers();
    const policy = headers["content-security-policy"];
    expect(policy, path).toContain("frame-ancestors 'none'");
    expect(headers["x-frame-options"], path).toBe("DENY");
    expect(headers["x-content-type-options"], path).toBe("nosniff");
    const script = policy.split("; ").find((part) => part.startsWith("script-src"))!;
    expect(script, path).not.toMatch(/unsafe-inline|unsafe-eval|\*|https?:/);
    seen.add(script);
  }
  // A nonce that repeats could be guessed.
  expect(seen.size).toBe(8);
  const embedded = (await request.get("/whop")).headers();
  expect(embedded["content-security-policy"]).toContain("frame-ancestors https://whop.com https://*.whop.com");
  expect(embedded["x-frame-options"]).toBeUndefined();
});

test("markup in a finding stays text, and a script that reaches the page cannot run", async ({ page, baseURL }) => {
  await api(page, baseURL!);
  const refused: string[] = [];
  page.on("console", (message) => { if (/Content Security Policy/i.test(message.text())) refused.push(message.text()); });
  await page.goto(`/runs/${run}/findings/hostile`);
  await expect(page.getByText(attack).first()).toBeVisible({ timeout: 35_000 });
  expect(refused, "the application's own scripts are allowed").toEqual([]);
  // Even if escaping failed one day, the policy stops both forms.
  await page.evaluate(() => {
    const holder = document.createElement("div");
    holder.innerHTML = `<img src="data:image/png;base64,x" onerror="window.__ran='handler'">`;
    document.body.append(holder);
    const script = document.createElement("script");
    script.setAttribute("nonce", "guess");
    script.textContent = "window.__ran='inline'";
    document.body.insertAdjacentHTML("beforeend", script.outerHTML);
    document.body.insertAdjacentHTML("beforeend", `<iframe srcdoc="<script>parent.__ran='frame'</script>"></iframe>`);
  });
  await page.waitForTimeout(500);
  expect(await page.evaluate(() => (window as unknown as { __ran?: string }).__ran)).toBeUndefined();
  expect(refused.length).toBeGreaterThan(0);
});

for (const path of ["/", "/login", "/dashboard", "/onboarding", "/settings", "/settings/billing", "/whop"]) {
  test(`the policy blocks nothing that ${path} needs`, async ({ page, baseURL }) => {
    await api(page, baseURL!);
    const problems: string[] = [];
    page.on("console", (message) => { if (/Content Security Policy/i.test(message.text())) problems.push(message.text()); });
    await page.goto(path, { waitUntil: "networkidle" });
    expect(problems).toEqual([]);
  });
}
