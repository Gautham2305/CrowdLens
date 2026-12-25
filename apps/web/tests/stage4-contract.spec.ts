import { expect, test } from "@playwright/test";
import { serveRun } from "./findings-api";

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
      membership_role: "owner", capabilities: ["run.manage", "finding.triage", "report.export"],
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
  const links = page.getByRole("link", { name: /^Report of / });
  await expect(links).toHaveCount(50, { timeout: 35_000 });
  await older.click();
  await expect(links).toHaveCount(100);
  await older.click();
  await expect(links).toHaveCount(120);
  await expect(older).toHaveCount(0);
  await expect(links.last()).toHaveAttribute("href", "/runs/history-119/report");
});

test("a failed cancellation remains visible and retryable", async ({ page }) => {
  await serveRun(page, "history-0", { ...runs[0], status: "running", personas: [], sessions: [] }, []);
  await page.route("**/api/runs/history-0/events", route => route.fulfill({
    contentType: "text/event-stream", body: 'id: 1\ndata: {"type":"phase","phase":"agents"}\n\n',
  }));
  await page.route("**/api/runs/history-0/cancel", route => route.fulfill({
    status: 500, contentType: "text/html", body: "<p>internal-fixture-error</p>",
  }));
  await page.goto("/runs/history-0/live", { waitUntil: "domcontentloaded" });
  const abort = page.getByRole("button", { name: "Stop run" });
  await abort.click({ timeout: 35_000 });
  await page.getByRole("dialog").getByRole("button", { name: "Stop run" }).click();
  await expect(page.getByText(/Stopping could not be confirmed/)).toBeVisible();
  await expect(abort).toBeEnabled();
  await expect(page.getByText("internal-fixture-error")).toHaveCount(0);
});

test("legacy replay and unsigned verdicts stay visible without confirmation", async ({ page }) => {
  const row = { id: "old", title: "Earlier issue", engine: "functional", severity: "high",
    disposition: "confirmed_defect", confidence: .95, provenance: "observed", status: "open" };
  for (const version of [1, 2]) {
    const id = "history-" + version;
    const signed = { contract_version: version, replay_status: "reproduced", independent_verification: "independently_verified" };
    await serveRun(page, id, { ...runs[version], contract_version: version, manifest_verified: version === 1 }, [{ ...row, ...signed }]);
    await page.goto("/runs/" + id + "/report", { waitUntil: "domcontentloaded" });
    const issue = page.getByRole("link", { name: /Earlier issue/ });
    await expect(issue).toContainText("Not confirmed", { timeout: 35_000 });
    await expect(issue).toContainText(version === 1 ? "Made by an older version" : "The signature could not be checked");
    await page.getByLabel("Kind of evidence").selectOption("confirmed_defect");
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
  const sent: string[] = [];
  await serveRun(page, "history-0", { ...runs[0], contract_version: 2, manifest_verified: true, coverage_map: [], summary: {} }, findings, sent);
  await page.goto("/runs/history-0/report", { waitUntil: "domcontentloaded" });
  await page.getByText("Fixture issue 0", { exact: true }).waitFor({ timeout: 35_000 });
  // The list arrives in pages. The report never downloads every finding.
  expect(sent.every((path) => path.endsWith("findings_limit=0") || path.includes("limit=40"))).toBe(true);
  await expect(page.getByRole("link", { name: /Fixture issue/ })).toHaveCount(40);
  await page.getByRole("navigation", { name: "Finding pages" }).getByRole("button", { name: "Next" }).click();
  await expect(page.getByText("Fixture issue 40", { exact: true })).toBeVisible();
  await page.getByLabel("Kind of evidence").selectOption("confirmed_defect");
  await expect(page.getByText("Fixture issue 1999")).toBeVisible();
  await expect(page.getByText("Fixture issue 40", { exact: true })).toHaveCount(0);
});

test("a customer who returns from the checkout sees each state of the payment", async ({ page }) => {
  let state = "awaiting_payment";
  await page.addInitScript(() => sessionStorage.setItem("crowdlens-checkout", "checkout-1"));
  await page.route("**/api/billing/checkouts/checkout-1", (route) => route.fulfill({ json: { state } }));
  const back = () => page.goto("/settings/billing?checkout=returned", { waitUntil: "domcontentloaded" });
  await back();
  await expect(page.getByText(/^Waiting for the payment provider/)).toBeVisible({ timeout: 35_000 });
  await expect(page.getByText(/credits are ready/)).toHaveCount(0);
  // The page finds out by itself.
  state = "credited";
  await expect(page.getByText("Paid. Your credits are ready to use.")).toBeVisible();
  for (const [next, words] of [["paid_pending_credit", /do not have to pay again/], ["failed", /no credits were added. You can try again/], ["expired", /expired without a payment. Start a new one below/]] as const) {
    state = next;
    await back();
    await expect(page.getByText(words)).toBeVisible();
  }
});

test("a failed run says why and shows no step as done", async ({ page }) => {
  const reason = "The entry page answered with HTTP 503, so no persona could start.";
  await serveRun(page, "history-0", { ...runs[0], status: "failed", personas: [], sessions: [], credits_settled: 0, summary: { stopped_reason: reason } }, []);
  for (const part of ["live", "report"]) {
    await page.goto(`/runs/history-0/${part}`, { waitUntil: "domcontentloaded" });
    await expect(page.getByText(`${reason} You were not charged.`)).toBeVisible({ timeout: 35_000 });
    await expect(page.getByText(", done")).toHaveCount(0);
  }
});

test("the report shows first where visitors stopped, and hides none of them", async ({ page }) => {
  const endings = ["goal_verified", "gave_up", "goal_verified", "allowance_exhausted", ...Array(10).fill("goal_verified")];
  await serveRun(page, "history-0", { ...runs[0], agent_count: 14, summary: {}, credits_settled: 14, credits_reserved: 14,
    personas: endings.map((_, index) => ({ id: `p${index}`, name: `Visitor ${index + 1}`, mission: { title: "Find the price" } })),
    sessions: endings.map((termination, index) => ({ id: `s${index}`, persona_id: `p${index}`, status: "completed", step_count: index + 1, termination,
      outcome_verified: termination === "goal_verified", ended_at: { url: "https://example.test/pricing", headings: ["Prices"] } })) }, []);
  await page.goto("/runs/history-0/report", { waitUntil: "domcontentloaded" });
  const lanes = page.getByRole("list", { name: "Personas" }).getByRole("listitem");
  await expect(lanes).toHaveCount(8, { timeout: 35_000 });
  await expect(lanes.nth(0)).toHaveText(/Visitor 2.*Gave up.*On “Prices”.*2 steps/);
  await expect(lanes.nth(1)).toHaveText(/Visitor 4.*Our limit for this run was reached/);
  await page.getByRole("button", { name: "Show all 14 personas" }).click();
  await expect(lanes).toHaveCount(14);
  await expect(lanes.getByText("Reached the goal")).toHaveCount(12);
});
