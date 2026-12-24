import { expect, test } from "@playwright/test";

test.use({
  launchOptions: { executablePath: process.env.E2E_CHROMIUM_EXECUTABLE },
  serviceWorkers: "block",
  trace: "off", screenshot: "off",
});
test.describe.configure({ timeout: 120_000 });

const runs = Array.from({ length: 120 }, (_, index) => ({
  id: "history-" + index, project_id: "fixture", mode: "observe", status: "completed",
  agent_count: 1, actual_cost_usd: 0, created_at: "2026-01-01T00:00:00Z",
}));

test.beforeEach(async ({ page, baseURL }) => {
  await page.route("**/*", async route => {
    const url = new URL(route.request().url());
    if (url.origin !== baseURL) return route.abort();
    if (url.pathname === "/api/auth/me") return route.fulfill({ json: {
      user: { id: "user", email: "reader@example.test", name: "Offline", role: "user" },
      organization: { id: "org", name: "Test", credit_balance: 20, reserved_credits: 0 },
      membership_role: "owner",
    } });
    if (url.pathname === "/api/projects") return route.fulfill({ json: [] });
    if (url.pathname === "/api/runs") {
      const before = url.searchParams.get("before");
      const offset = before ? runs.findIndex(row => row.id === before) + 1 : 0;
      return route.fulfill({ json: runs.slice(offset, offset + 50) });
    }
    if (url.pathname.startsWith("/api/")) return route.fulfill({ status: 404, json: {} });
    return route.continue();
  });
});

test("all 120 run reports are reachable in order", async ({ page }) => {
  await page.goto("/dashboard", { waitUntil: "domcontentloaded" });
  const older = page.getByRole("button", { name: "Load older runs" });
  const links = page.getByRole("link", { name: "Report", exact: true });
  await expect(links).toHaveCount(50, { timeout: 35_000 });
  await older.click();
  await expect(links).toHaveCount(100);
  await older.click();
  await expect(links).toHaveCount(120);
  await expect(older).toHaveCount(0);
  await expect(links.last()).toHaveAttribute("href", "/runs/history-119/report");
});

test("a failed cancellation remains visible and retryable", async ({ page }) => {
  await page.route("**/api/runs/history-0", route => route.fulfill({ json: {
    ...runs[0], status: "running", personas: [], sessions: [], findings: [],
  } }));
  await page.route("**/api/runs/history-0/events", route => route.fulfill({
    contentType: "text/event-stream", body: 'id: 1\ndata: {"type":"phase","phase":"agents"}\n\n',
  }));
  await page.route("**/api/runs/history-0/cancel", route => route.fulfill({
    status: 500, contentType: "text/html", body: "<p>internal-fixture-error</p>",
  }));
  await page.goto("/runs/history-0/live", { waitUntil: "domcontentloaded" });
  const abort = page.getByRole("button", { name: "Abort run" });
  await abort.click({ timeout: 35_000 });
  await expect(page.getByText(/Could not confirm cancellation/)).toBeVisible();
  await expect(abort).toBeEnabled();
  await expect(page.getByText("internal-fixture-error")).toHaveCount(0);
});

test("legacy replay and unsigned verdicts stay visible without confirmation", async ({ page }) => {
  const row = { id: "old", title: "Earlier issue", engine: "functional", severity: "high",
    disposition: "confirmed_defect", confidence: .95, provenance: "observed", status: "open" };
  for (const version of [1, 2]) {
    const id = "history-" + version;
    await page.route("**/api/runs/" + id, route => route.fulfill({ json: {
      ...runs[version], contract_version: version, manifest_verified: version === 1,
      findings: [{ ...row, contract_version: version, replay_status: "reproduced",
        independent_verification: "independently_verified" }],
    } }));
    await page.goto("/runs/" + id + "/report", { waitUntil: "domcontentloaded" });
    const issue = page.getByRole("link", { name: /Earlier issue/ });
    await expect(issue).toContainText("unconfirmed candidate", { timeout: 35_000 });
    await expect(issue).toContainText(version === 1 ? "legacy evidence" : "verification unavailable");
    await page.getByLabel("Filter by evidence disposition").selectOption("confirmed_defect");
    await expect(issue).toHaveCount(0);
  }
});

test("2,000 findings retain filtering with a bounded first render", async ({ page }) => {
  const findings = Array.from({ length: 2000 }, (_, n) => ({
    id: "finding-" + n, title: "Fixture issue " + n, severity: "medium", provenance: "observed",
    engine: "functional", status: "open", disposition: n === 1999 ? "confirmed_defect" : "reproduced_candidate",
    contract_version: 2, replay_status: "reproduced",
    independent_verification: n === 1999 ? "independently_verified" : "not_attempted",
    summary: "Offline list rendering fixture",
  }));
  let start = 0;
  await page.route("**/api/runs/history-0", route => {
    start = performance.now();
    return route.fulfill({ json: { ...runs[0], contract_version: 2, manifest_verified: true, findings, coverage_map: [], summary: {} } });
  });
  await page.goto("/runs/history-0/report", { waitUntil: "domcontentloaded" });
  await page.getByText("Fixture issue 0", { exact: true }).waitFor({ timeout: 35_000 });
  console.log("LOCAL_REPORT_MS_FROM_FIXTURE=" + Math.round(performance.now() - start));
  await expect(page.getByRole("link", { name: /Open workbench/ })).toHaveCount(40);
  await page.getByRole("navigation", { name: "Finding pages" }).getByRole("button", { name: "Next" }).click();
  await expect(page.getByText("Fixture issue 40", { exact: true })).toBeVisible();
  await page.getByLabel("Filter by evidence disposition").selectOption("confirmed_defect");
  await expect(page.getByText("Fixture issue 1999")).toBeVisible();
  await expect(page.getByText("Fixture issue 40", { exact: true })).toHaveCount(0);
});
