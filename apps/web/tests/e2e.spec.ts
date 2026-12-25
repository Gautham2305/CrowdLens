import { test, expect } from "@playwright/test";
import fs from "node:fs";
import path from "node:path";

const SCREENSHOT_DIR = path.resolve(__dirname, "../../../.crowdlens-artifacts/visual-qa");
fs.mkdirSync(SCREENSHOT_DIR, { recursive: true });

const AXE_SOURCE = fs.readFileSync(require.resolve("axe-core/axe.min.js"), "utf8");

async function runAxeNoCriticalOrSerious(page: import("@playwright/test").Page, label: string) {
  // A script tag would be refused by the page's own policy, as it should be.
  await page.evaluate(AXE_SOURCE);
  const results = await page.evaluate(async () => {
    // @ts-expect-error axe injected globally
    return await window.axe.run(document, {
      runOnly: { type: "tag", values: ["wcag2a", "wcag2aa", "wcag21aa"] },
    });
  });
  const severe = (results.violations || []).filter(
    (v: { impact?: string }) => v.impact === "critical" || v.impact === "serious"
  );
  if (severe.length > 0) {
    console.error(`WCAG violations on ${label}:`, JSON.stringify(severe, null, 2));
  }
  expect(severe, `Expected 0 critical/serious WCAG violations on ${label}`).toHaveLength(0);
}

test.describe("CrowdLens Visual QA, Accessibility & E2E Journeys", () => {
  test("Landing page: desktop, tablet, mobile, light/dark themes, reduced motion & zero severe WCAG issues", async ({
    page,
  }) => {
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.goto("/", { waitUntil: "networkidle" });
    await expect(page.getByText("CrowdLens").first()).toBeVisible();
    await runAxeNoCriticalOrSerious(page, "landing-dark-desktop");
    await page.screenshot({ path: path.join(SCREENSHOT_DIR, "01-landing-dark-1440.png"), fullPage: false });

    // Toggle to light theme if theme switch exists
    const themeBtn = page.getByRole("button", { name: /Switch to light theme|Switch to dark theme/i }).first();
    if (await themeBtn.isVisible()) {
      await themeBtn.click();
      await page.waitForTimeout(200);
      await runAxeNoCriticalOrSerious(page, "landing-light-desktop");
      await page.screenshot({ path: path.join(SCREENSHOT_DIR, "02-landing-light-1440.png"), fullPage: false });
      await themeBtn.click();
      await page.waitForTimeout(150);
    }

    // Tablet 768px & Mobile 390px horizontal overflow check
    for (const vp of [
      { width: 768, height: 1024, name: "03-landing-tablet-768.png" },
      { width: 390, height: 844, name: "04-landing-mobile-390.png" },
    ]) {
      await page.setViewportSize({ width: vp.width, height: vp.height });
      await page.waitForTimeout(150);
      const overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
      expect(overflow, `No horizontal overflow at ${vp.width}px`).toBeLessThanOrEqual(2);
      await page.screenshot({ path: path.join(SCREENSHOT_DIR, vp.name), fullPage: false });
    }

    // Reduced motion emulation
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.goto("/login", { waitUntil: "networkidle" });
    await runAxeNoCriticalOrSerious(page, "login");
    await page.screenshot({ path: path.join(SCREENSHOT_DIR, "05-login-1440.png"), fullPage: false });
  });

  test("Authenticated Observatory, Billing, Settings, Admin & Project flows via APP_ENV=test session", async ({
    page,
    request,
  }) => {
    // Establish genuine HttpOnly session cookie via test-only endpoint (APP_ENV=test)
    const loginRes = await request.post("/api/auth/test-session", {
      data: { email: "qa-founder@crowdlens.local", name: "QA Founder", role: "admin" },
    });
    expect(loginRes.ok()).toBeTruthy();

    // Transfer cookie into browser context via page.evaluate fetch on same origin
    await page.goto("/login", { waitUntil: "networkidle" });
    await page.evaluate(async () => {
      await fetch("/api/auth/test-session", {
        method: "POST",
        credentials: "include",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ email: "qa-founder@crowdlens.local", name: "QA Founder", role: "admin" }),
      });
    });

    // Dashboard
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.goto("/dashboard", { waitUntil: "networkidle" });
    await expect(page.getByText(/Observatory/i).first()).toBeVisible();
    await runAxeNoCriticalOrSerious(page, "dashboard");
    await page.screenshot({ path: path.join(SCREENSHOT_DIR, "06-dashboard-1440.png"), fullPage: false });

    // Whop Commercial Billing Dashboard
    await page.goto("/settings/billing", { waitUntil: "networkidle" });
    await expect(page.getByText(/Whop subscriptions & one-time credit packs/i)).toBeVisible();
    await runAxeNoCriticalOrSerious(page, "billing");
    await page.screenshot({ path: path.join(SCREENSHOT_DIR, "07-billing-whop-1440.png"), fullPage: false });

    // Workspace Settings & GDPR
    page.on("pageerror", (err) => console.error("PAGEERROR:", err));
    await page.goto("/settings", { waitUntil: "domcontentloaded" });
    await page.waitForLoadState("networkidle");
    await expect(page.getByText(/Evidence & artifact retention/i)).toBeVisible();
    await runAxeNoCriticalOrSerious(page, "settings");
    await page.screenshot({ path: path.join(SCREENSHOT_DIR, "08-settings-1440.png"), fullPage: false });

    // Founder Admin Console
    await page.goto("/admin", { waitUntil: "domcontentloaded" });
    await page.waitForLoadState("networkidle");
    await expect(page.getByText(/Global LLM spend vs experiment cap/i)).toBeVisible();
    await runAxeNoCriticalOrSerious(page, "admin");
    await page.screenshot({ path: path.join(SCREENSHOT_DIR, "09-admin-1440.png"), fullPage: false });
  });
});
