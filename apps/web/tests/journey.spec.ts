import fs from "node:fs";
import path from "node:path";
import { type Browser, expect, type Page, test } from "@playwright/test";

/**
 * The whole product against its real API, worker and database (scripts/e2e.sh). Only the model answers are scripted.
 * The tests share one workspace and run in order.
 */
test.use({ launchOptions: { executablePath: process.env.E2E_CHROMIUM_EXECUTABLE } });
test.describe.configure({ mode: "serial", timeout: 240_000 });

const TARGET = "http://127.0.0.1:8765";
const OWNER = "owner@crowdlens.local";
const AXE = fs.readFileSync(require.resolve("axe-core/axe.min.js"), "utf8");
const SHOTS = process.env.E2E_SCREENSHOTS;

let page: Page;
let project = "";
let run = "";
let finding = "";
let persona = "";
const faults: string[] = [];

async function signIn(target: Page, email: string, role = "user") {
  const reply = await target.request.post("/api/auth/test-session", { headers: { Origin: process.env.E2E_BASE_URL! }, data: { email, name: email.split("@")[0], role } });
  expect(reply.ok(), await reply.text()).toBe(true);
}

async function open(browser: Browser, email?: string, role?: string) {
  const context = await browser.newContext({ baseURL: process.env.E2E_BASE_URL, viewport: { width: 1280, height: 900 }, reducedMotion: "reduce" });
  const next = await context.newPage();
  next.on("pageerror", (error) => faults.push(`${next.url()}: ${error.message}`));
  if (email) await signIn(next, email, role);
  return next;
}

const panel = (title: string | RegExp) => page.locator("section", { has: page.getByRole("heading", { name: title }) }).last();

/** No serious accessibility problem and no sideways scrolling, on a phone, a tablet and a desktop, in both themes. */
async function audit(target: Page, address: string, name: string) {
  for (const width of process.env.E2E_QUICK ? [360] : [360, 768, 1440]) {
    await target.setViewportSize({ width, height: 900 });
    await target.goto(address);
    await expect(target.locator("[aria-busy=true]")).toHaveCount(0, { timeout: 20_000 });
    await target.waitForLoadState("networkidle").catch(() => undefined);
    for (const theme of ["dark", "light"]) {
      await target.evaluate((value) => { document.documentElement.setAttribute("data-theme", value); }, theme);
      // An inherited colour changes one frame after its parent.
      await target.waitForTimeout(150);
      if (SHOTS) await target.screenshot({ path: path.join(SHOTS, `${name}-${width}-${theme}.png`), fullPage: true });
      const wide = await target.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
      expect(wide, `${name} scrolls sideways at ${width}px`).toBeLessThanOrEqual(0);
      await target.evaluate(AXE);
      const severe = await target.evaluate(async () => {
        // @ts-expect-error axe was added above
        const result = await window.axe.run(document, { runOnly: { type: "tag", values: ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"] } });
        return result.violations.map((item: { id: string; nodes: Array<{ target: string[]; failureSummary: string }> }) =>
          `${item.id}: ${item.nodes.slice(0, 3).map((node) => `${node.target.join(" ")} ${node.failureSummary}`).join(" | ")}`);
      });
      expect(severe, `${name} at ${width}px, ${theme}`).toEqual([]);
    }
  }
  await target.setViewportSize({ width: 1280, height: 900 });
}

test.beforeAll(async ({ browser }) => {
  if (SHOTS) fs.mkdirSync(SHOTS, { recursive: true });
  page = await open(browser);
});
test.afterEach(() => { expect(faults.splice(0)).toEqual([]); });

test("a visitor who is not signed in is sent to sign in and back", async () => {
  await page.goto("/settings/billing");
  await page.getByRole("main").getByRole("link", { name: "Sign in" }).click();
  await expect(page).toHaveURL(/\/login\?next=%2Fsettings%2Fbilling$/);
  await expect(page.getByText("Sign-in is not set up on this server.")).toBeVisible();
  await audit(page, "/login", "login");
  await audit(page, "/", "landing");
  await audit(page, "/legal/privacy", "legal");
  await audit(page, "/help", "help");
  await audit(page, "/whop", "whop");
});

test("a new customer adds a project, proves ownership and chooses what may be read", async () => {
  await signIn(page, OWNER);
  await page.goto("/dashboard");
  await audit(page, "/dashboard", "dashboard-empty");
  await audit(page, "/onboarding", "onboarding");
  await page.getByLabel("Project name").fill("Parcel desk");
  await page.getByLabel("Address").fill(`${TARGET}/saas`);
  await page.getByRole("button", { name: "Add project" }).click();
  await expect(page).toHaveURL(/\/projects\/[0-9a-f-]{36}$/);
  project = page.url().split("/").pop()!;

  const proof = panel(/Prove that this site is yours/);
  await proof.getByRole("button", { name: "Get the code" }).click();
  await expect(proof.locator("code")).toHaveCount(2);
  const [place, token] = await proof.locator("code").allTextContents();
  await proof.getByRole("button", { name: "Check now" }).click();
  await expect(proof.getByText(/Not found yet/)).toBeVisible();
  await audit(page, `/projects/${project}`, "project-pending");

  // The code survives the reload and the failed check.
  await page.request.put(place, { data: token });
  await proof.getByRole("button", { name: "Check now" }).click();
  await expect(proof.getByText("Verified", { exact: true })).toBeVisible();

  const scope = panel(/Choose what may be read/);
  await scope.getByLabel(/Opening these addresses does not change data/).check();
  await scope.getByRole("button", { name: "Save" }).click();
  await expect(scope.getByText("Whole site", { exact: true })).toBeVisible();
  await audit(page, `/projects/${project}`, "project");
});

test("the owner allows pictures of defects before the run", async () => {
  await page.goto("/settings");
  const box = page.getByLabel("Keep pictures of confirmed defects");
  await expect(box).not.toBeChecked();
  await box.click();
  await expect(page.getByText("New runs keep pictures.")).toBeVisible();
  await expect(box).toBeChecked();
});

test("a run goes from the form to a report that shows what was found", async () => {
  await audit(page, `/projects/${project}/new-run`, "new-run");
  await page.getByLabel(/^Personas: /).fill("2");
  await expect(page.getByRole("main").getByText("20 credits")).toBeVisible();
  await page.getByRole("button", { name: "Start run" }).click();
  await expect(page).toHaveURL(/\/runs\/[0-9a-f-]{36}\/live$/);
  run = page.url().split("/")[4];
  await page.getByRole("link", { name: "Open the report" }).click({ timeout: 200_000 });
  await expect(page.getByText("2 of 2", { exact: true }).first()).toBeVisible();
  await expect(page.getByText("The evidence is signed and unchanged since the run.")).toBeVisible();
  await expect(page.getByRole("link", { name: /Not rated|Low|Medium|High/ }).first()).toBeVisible();
  for (const [part, name] of [["live", "live"], ["report", "report"], ["journeys", "journeys"], ["performance", "performance"], ["load", "load"]]) {
    await audit(page, `/runs/${run}/${part}`, name);
  }
});

test("a finding explains itself, and a decision about it is kept", async () => {
  await page.goto(`/runs/${run}/report`);
  await page.getByRole("link", { name: /alternative text|image/i }).first().click();
  await expect(page.getByRole("heading", { name: "How to fix it" })).toBeVisible();
  const picture = page.getByRole("img", { name: /^Visual evidence for/ });
  await expect(picture).toBeVisible();
  expect(await picture.evaluate((image: HTMLImageElement) => image.naturalWidth)).toBeGreaterThan(0);
  await page.getByLabel("State").selectOption("accepted");
  await expect(page.getByText("Saved.")).toBeVisible();
  await page.reload();
  await expect(page.getByLabel("State")).toHaveValue("accepted");
  finding = page.url();
  await audit(page, finding, "finding");
});

test("a persona shows its steps and answers a question", async () => {
  await page.goto(`/runs/${run}/journeys`);
  await expect(page.getByText("2 of 2", { exact: true })).toBeVisible();
  await page.getByRole("link", { name: /^Steps of / }).first().click();
  await expect(page.getByRole("heading", { name: /^Step \d+: / })).toBeVisible();
  await expect(page.getByText("none is stored", { exact: false })).toBeVisible();
  await expect(page.getByText(/Uses .+ for the first time\./)).toBeVisible();
  await page.getByLabel("Question").fill("What did you open first?");
  await page.getByRole("button", { name: "Ask", exact: true }).click();
  await expect(page.getByText("I opened the collection guide first.")).toBeVisible({ timeout: 40_000 });
  await expect(page.getByText("9 questions left for this run")).toBeVisible();
  await expect(page.getByRole("button", { name: "Step 99" })).toHaveCount(0);
  persona = page.url();
  await audit(page, persona, "persona");
});

test("reports download, and a worker makes the PDF", async () => {
  await page.goto(`/runs/${run}/report`);
  const files = panel("Download");
  await files.getByRole("button", { name: "Make PDF" }).click();
  await expect(files.getByRole("link", { name: "Download PDF" })).toBeVisible({ timeout: 60_000 });
  for (const [label, start] of [["PDF", "%PDF-"], ["Web page", "<!"], ["JSON", "{"], ["SARIF", "{"], ["JUnit", "<testsuite"]]) {
    const href = await files.getByRole("link", { name: `Download ${label}`, exact: true }).getAttribute("href");
    const reply = await page.request.get(href!);
    expect(reply.status(), label).toBe(200);
    expect((await reply.body()).toString("latin1").trimStart().toLowerCase().startsWith(start.toLowerCase()), label).toBe(true);
  }
});

test("a volunteer answers through a link, without an account", async ({ browser }) => {
  await page.goto(`/runs/${run}/report`);
  const people = panel("Ask real people");
  await people.getByLabel("Task", { exact: true }).fill("Find the opening time");
  await people.getByLabel("What should the person do?").fill("Open the site and find when parcels can be collected.");
  await people.getByRole("button", { name: "Create link" }).click();
  const link = (await people.locator("code").textContent())!;
  const guest = await open(browser);
  await audit(guest, new URL(link).pathname, "companion");
  await guest.getByLabel(/Who are you/).fill("New customer");
  await guest.getByLabel(/Did you finish/).selectOption("no");
  await guest.getByLabel(/What was unclear/).fill("The word collection.");
  await guest.getByRole("button", { name: "Send answer" }).click();
  await expect(guest.getByRole("heading", { name: "Thank you" })).toBeFocused();
  await page.reload();
  await expect(people.getByText(/New customer: did not finish/)).toBeVisible();
  await people.getByRole("button", { name: "Close Find the opening time" }).click();
  await page.getByRole("dialog").getByRole("button", { name: "Close link" }).click();
  await expect(people.getByText("Closed", { exact: true })).toBeVisible();
  await guest.reload();
  await expect(guest.getByRole("button", { name: "Send answer" })).toHaveCount(0);
  await guest.context().close();
});

test("load runs only with a permission, and its result has no invented numbers", async () => {
  await page.goto(`/runs/${run}/load`);
  await expect(page.getByText("Load tests are not allowed for this environment")).toBeVisible();
  await page.goto(`/projects/${project}`);
  const sandbox = panel(/Allow changes on a test copy/);
  await sandbox.getByLabel(/I confirm that this environment is a non-production copy/).check();
  await sandbox.getByRole("button", { name: "Record the statement" }).click();
  await expect(sandbox.getByText("Sandbox", { exact: true })).toBeVisible();
  const load = panel(/Allow load tests/);
  await load.getByLabel("Who allows this?").fill("Site owner");
  await load.getByLabel("Most visitors at once").fill("5");
  await load.getByRole("button", { name: "Allow load tests" }).click();
  await expect(load.getByText(/Up to 5 visitors/)).toBeVisible();
  await page.goto(`/runs/${run}/load`);
  await page.getByLabel("Visitors at once").fill("3");
  await page.getByLabel("Seconds").fill("10");
  await page.getByRole("button", { name: "Start the test" }).click();
  await expect(page.getByRole("heading", { name: "3 visitors at once" })).toBeVisible();
  await expect(page.getByText("Completed", { exact: true })).toBeVisible({ timeout: 90_000 });
  await expect(page.getByText("95% answered within")).toBeVisible();
  await audit(page, `/runs/${run}/load`, "load-done");
  await page.goto(`/projects/${project}`);
  await load.getByRole("button", { name: "Withdraw" }).click();
  await expect(load.getByText(/Permission withdrawn/)).toBeVisible();
});

test("settings and billing work and say what is true", async () => {
  await audit(page, "/settings", "settings");
  await page.getByLabel(/^Days/).fill("30");
  await panel("How long evidence is kept").getByRole("button", { name: "Save" }).click();
  await expect(page.getByLabel(/^Days/)).toHaveValue("30");
  await page.reload();
  await expect(page.getByLabel(/^Days/)).toHaveValue("30");
  await audit(page, "/settings/billing", "billing");
  await audit(page, "/dashboard", "dashboard");
});

test("the owner invites a colleague, who joins, switches workspace and is removed", async ({ browser }) => {
  await page.goto("/settings");
  const people = panel("People");
  await people.getByLabel(/^Email address/).fill("colleague@crowdlens.local");
  await people.getByRole("button", { name: "Create invitation" }).click();
  const link = await people.getByLabel("Invitation link").inputValue();
  await expect(people.getByText(/Invited as member/)).toBeVisible();

  const guest = await open(browser);
  await guest.goto(new URL(link).pathname + new URL(link).hash);
  await expect(guest).toHaveURL(/\/join$/);
  await expect(guest.getByRole("link", { name: "Sign in" })).toHaveAttribute("href", "/login?next=%2Fjoin");
  await signIn(guest, "stranger@crowdlens.local");
  await guest.reload();
  await guest.getByRole("button", { name: "Join" }).click();
  await expect(guest.getByText(/another email address/)).toBeVisible();
  await signIn(guest, "colleague@crowdlens.local");
  await audit(guest, "/join", "join");
  await guest.getByRole("button", { name: "Join" }).click();
  await expect(guest).toHaveURL(/\/dashboard$/);
  await expect(guest.locator(`a[href="/projects/${project}"]`).first()).toBeVisible();
  const workspaces = guest.getByRole("complementary").getByRole("combobox", { name: "Workspace" });
  await workspaces.selectOption({ label: "colleague's Workspace" });
  await expect(guest.getByRole("complementary").getByText("20 credits")).toBeVisible();
  await expect(guest.locator(`a[href="/projects/${project}"]`)).toHaveCount(0);

  await page.reload();
  await audit(page, "/settings", "settings-team");
  await page.getByRole("button", { name: "Remove colleague" }).click();
  await page.getByRole("dialog").getByRole("button", { name: "Remove", exact: true }).click();
  await expect(people.getByText("colleague no longer has access.")).toBeVisible();
  await guest.reload();
  await expect(guest.getByRole("complementary").getByText("colleague's Workspace")).toBeVisible();
  await guest.context().close();
});

test("a server error stays visible for every kind of change", async () => {
  await page.route("**/api/**", (route) => route.request().method() === "GET" ? route.continue()
    : route.fulfill({ status: 500, contentType: "text/html", body: "<p>internal-fixture-error</p>" }));
  const press = (name: string | RegExp) => async () => { await page.getByRole("button", { name, exact: typeof name === "string" }).first().click(); };
  const changes: Array<[string, () => Promise<void>]> = [
    ["/onboarding", async () => {
      await page.getByLabel("Project name").fill("Other");
      await page.getByLabel("Address").fill("https://other.example.com");
      await press("Add project")();
    }],
    [`/projects/${project}`, async () => { await press("Withdraw proof")(); await page.getByRole("dialog").getByRole("button", { name: "Withdraw", exact: true }).click(); }],
    [`/projects/${project}`, press("Suggest from the first page")],
    [`/projects/${project}`, async () => { await page.getByLabel(/Opening these addresses/).check(); await panel(/Choose what may be read/).getByRole("button", { name: "Save" }).click(); }],
    [`/projects/${project}`, async () => { await page.getByLabel("Who allows this?").fill("Site owner"); await press("Allow load tests")(); }],
    [`/projects/${project}`, press(/^Schedule for/)],
    [`/runs/${run}/report`, async () => {
      await page.getByLabel("Task", { exact: true }).fill("Another task");
      await page.getByLabel("What should the person do?").fill("Do something on the site.");
      await press("Create link")();
    }],
    ["/settings", async () => { await page.getByLabel(/^Days/).fill("40"); await panel("How long evidence is kept").getByRole("button", { name: "Save" }).click(); }],
    ["/settings", async () => { await page.getByLabel(/Send page content/).click(); }],
    ["/settings", press("Sign out on every device")],
    ["/settings", async () => { await page.getByLabel("Email address of their Google account").fill("new@example.test"); await press("Create invitation")(); }],
    ["/settings/billing", press(/^Link account/)],
    [`/projects/${project}`, async () => {
      const form = panel("Test accounts");
      await form.getByLabel("Name", { exact: true }).fill("Demo");
      await form.getByLabel("User name or email").fill("demo@example.test");
      await form.getByLabel("Password").fill("not-a-real-one");
      await press("Store account")();
    }],
    [`/projects/${project}`, async () => { await panel("Webhooks").getByLabel(/^Address/).fill("https://hooks.example.com/x"); await panel("Webhooks").getByRole("checkbox").first().check(); await press("Add webhook")(); }],
    [`/projects/${project}`, async () => {
      await panel("Add an environment").getByLabel("Name").fill("Staging");
      await panel("Add an environment").getByLabel("Address").fill("https://staging.example.com");
      await press("Add environment")();
    }],
    [finding, async () => { await page.getByLabel("State").selectOption("open"); }],
    [persona, async () => { await page.getByLabel("Question").fill("Why did you stop?"); await press("Ask")(); }],
    ["/dashboard", press("Sign out")],
  ];
  for (const [address, change] of changes) {
    await test.step(`${address} ${change.toString().match(/"[^"]+"/)?.[0] ?? ""}`, async () => {
      await page.goto(address);
      await expect(page.locator("[aria-busy=true]")).toHaveCount(0, { timeout: 20_000 });
      await change();
      await expect(page.getByRole("main").getByRole("alert").or(page.getByRole("complementary").getByRole("alert")).filter({ hasText: /\S/ }).first()).toBeVisible();
      await expect(page.getByText("internal-fixture-error")).toHaveCount(0);
    });
  }
  await page.unroute("**/api/**");
  // Nothing changed behind the message.
  await page.goto(finding);
  await expect(page.getByLabel("State")).toHaveValue("accepted");
  await page.goto(`/projects/${project}`);
  await expect(panel("Test accounts").getByText("No test account stored")).toBeVisible();
  await expect(panel("Webhooks").getByText("No webhook yet")).toBeVisible();
});

test("each role sees only what it may do, and the API refuses the rest", async () => {
  const roles: Array<[string, { run: boolean; scope: boolean; billing: boolean }]> = [
    ["member", { run: false, scope: false, billing: false }], ["admin", { run: true, scope: false, billing: true }], ["owner", { run: true, scope: true, billing: true }]];
  for (const [role, may] of roles) {
    await page.request.put("http://127.0.0.1:8766/role", { data: { email: OWNER, role } });
    // A change of role ends the sessions that were opened with the old one.
    expect((await page.request.get("/api/auth/me")).status(), role).toBe(401);
    await signIn(page, OWNER);
    await page.goto(`/projects/${project}`);
    await expect(page.getByRole("heading", { name: /Choose what may be read/ })).toBeVisible();
    await expect(page.locator("[aria-busy=true]")).toHaveCount(0, { timeout: 20_000 });
    await expect(page.getByLabel(/Opening these addresses/)).toHaveCount(may.scope ? 1 : 0);
    await expect(page.getByRole("link", { name: "New run" }).first()).toBeVisible({ visible: may.run });
    const origin = { Origin: process.env.E2E_BASE_URL! };
    const environment = (await (await page.request.get(`/api/projects/${project}`)).json()).environments[0].id;
    const scope = await page.request.put(`/api/environments/${environment}/scope`, { headers: origin, data: { prefixes: ["/"], attested: true } });
    expect(scope.status(), role).toBe(may.scope ? 200 : 403);
    const summary = await page.request.get("/api/billing/summary");
    expect(summary.status(), role).toBe(may.billing ? 200 : 403);
    await audit(page, `/projects/${project}`, `project-${role}`);
    await audit(page, `/runs/${run}/report`, `report-${role}`);
    await page.goto("/admin");
    await expect(page.getByText("Model spend", { exact: true })).toHaveCount(0);
  }
});

test("the operator console opens for an operator only", async ({ browser }) => {
  const operator = await open(browser, "operator@crowdlens.local", "admin");
  await operator.goto("/admin");
  await expect(operator.getByText("Model spend", { exact: true })).toBeVisible();
  await expect(operator.getByRole("heading", { name: "Credit corrections" })).toBeVisible();
  await audit(operator, "/admin", "admin");
  await operator.context().close();
  const peer = await open(browser, "peer@example.test");
  await peer.goto(`/runs/${run}/report`);
  await expect(peer.getByRole("alert").filter({ hasText: /not found/i }).first()).toBeVisible();
  await peer.context().close();
});
