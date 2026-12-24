import { expect, test } from "@playwright/test";

test.use({ launchOptions: { executablePath: process.env.E2E_CHROMIUM_EXECUTABLE } });
test.describe.configure({ timeout: 120_000 });
const expectHydrated = expect.configure({ timeout: 35_000 });

const run = "report-contract";
const screenshot = "a".repeat(64);
const detail = "b".repeat(64);
const finding = (id: string, evidence_refs: Array<{ kind: string; sha256: string }>) => ({
  id, cluster_id: "test-cluster", category: "functional", engine: "functional", title: "Observed fixture symptom",
  summary: "Controlled contract test", provenance: "observed", severity: "medium", severity_breakdown: {},
  confidence: 0.9, disposition: "confirmed_defect", reproduction: null, evidence_refs, metrics: {}, affected: {}, standards: [],
  recommendation: {}, status: "open", regression_state: "new",
});

test.beforeEach(async ({ page, baseURL }) => {
  await page.route("**/*", route => {
    const url = new URL(route.request().url());
    if (url.origin !== baseURL) return route.abort();
    if (url.pathname.startsWith("/api/")) return route.fulfill({ status: 404, json: {} });
    return route.continue();
  });
  await page.route("**/api/auth/me", (route) => route.fulfill({ json: {
    user: { id: "user", email: "tester@example.test", name: "Local tester", role: "member" },
    organization: { id: "org", name: "Synthetic team", slug: "synthetic", credit_balance: 1, reserved_credits: 0 },
    membership_role: "member",
  } }));
  await page.route(`**/api/runs/${run}`, (route) => route.fulfill({ json: {
    id: run,
    summary: { performance_meta: {
      lab_vitals: [{ url: "https://report.example.test/fixture", fcp: 123, lcp: 456, ttfb: 72, cls: 0.025 }],
      lighthouse: [{ url: "https://report.example.test", scores: { performance: 91, accessibility: 98 } }],
      field_crux: { available: true, data: { record: { metrics: {
        largest_contentful_paint: { percentiles: { p75: 1500 } },
      } } } },
    } },
    findings: [finding("present", [{ kind: "screenshot", sha256: screenshot }, { kind: "evidence_json", sha256: detail }]),
      finding("empty", [])],
  } }));
  await page.route(`**/api/runs/${run}/artifacts/${screenshot}`, (route) => route.fulfill({
    contentType: "image/png",
    body: Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+Hj34AAAAASUVORK5CYII=", "base64"),
  }));
});

test("renders tagged evidence and explicitly marks missing replay and images", async ({ page }) => {
  await openReport(page, `/runs/${run}/findings/present`);
  await expectHydrated(page.getByRole("img", { name: "Visual evidence for Observed fixture symptom" }))
    .toHaveAttribute("src", `/api/runs/${run}/artifacts/${screenshot}`);
  await expect(page.getByText("legacy evidence", { exact: true })).toBeVisible();
  await expect(page.getByText("unconfirmed candidate", { exact: true })).toBeVisible();
  await expect(page.getByText("confirmed defect", { exact: true })).toHaveCount(0);
  await expect(page.getByRole("link", { name: "Open measured evidence JSON" }))
    .toHaveAttribute("href", `/api/runs/${run}/artifacts/${detail}`);
  await expect(page.getByText("Verified replay steps are unavailable for this finding.")).toBeVisible();
  await openReport(page, `/runs/${run}/findings/empty`);
  await expectHydrated(page.getByText(/No raster screenshot artifact was attached/)).toBeVisible();
  await expect(page.getByRole("button", { name: "Copy spec" })).toHaveCount(0);
});

test("renders the actual lab, Lighthouse and field telemetry shapes", async ({ page }) => {
  await openReport(page, `/runs/${run}/performance`);
  await expectHydrated(page.getByText("91", { exact: true })).toBeVisible();
  await expect(page.getByRole("cell", { name: "123 ms" })).toBeVisible();
  await expect(page.getByRole("cell", { name: "456 ms" })).toBeVisible();
  await expect(page.getByText("1500 ms", { exact: true })).toBeVisible();
});

async function openReport(page: import("@playwright/test").Page, path: string) {
  const response = page.waitForResponse((result) => result.url().endsWith(`/api/runs/${run}`) && result.ok(), {
    timeout: 45_000,
  });
  await page.goto(path, { waitUntil: "domcontentloaded" });
  await response;
}
