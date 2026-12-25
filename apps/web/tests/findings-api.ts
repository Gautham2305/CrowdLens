import type { Page } from "@playwright/test";

interface Row { id: string; engine: string; severity: string; disposition?: string }

const tally = (values: Array<string | undefined>) =>
  values.reduce<Record<string, number>>((all, value) => ({ ...all, [value ?? ""]: (all[value ?? ""] ?? 0) + 1 }), {});

/** Answers a run and its paged findings the way the API does. */
export async function serveRun(page: Page, id: string, run: Record<string, unknown>, rows: Row[], sent: string[] = []) {
  await page.route((url) => url.pathname === `/api/runs/${id}` || url.pathname.startsWith(`/api/runs/${id}/findings`), (route) => {
    const url = new URL(route.request().url());
    const contract = { contract_version: run.contract_version, manifest_verified: run.manifest_verified };
    const query = url.searchParams;
    sent.push(url.pathname + url.search);
    if (url.pathname === `/api/runs/${id}`) {
      return route.fulfill({ json: { ...run, id, findings_total: rows.length, findings: rows.slice(0, Number(query.get("findings_limit") ?? 200)) } });
    }
    const one = url.pathname.split("/findings/")[1];
    if (one) {
      const finding = rows.find((row) => row.id === one);
      return finding ? route.fulfill({ json: { ...contract, finding } }) : route.fulfill({ status: 404, json: { detail: "Finding not found" } });
    }
    const chosen = rows.filter((row) => (["engine", "severity", "disposition"] as const).every((key) => !query.get(key) || row[key] === query.get(key)));
    const offset = Number(query.get("offset") ?? 0);
    return route.fulfill({ json: { ...contract, total: chosen.length, findings: chosen.slice(offset, offset + Number(query.get("limit") ?? 40)),
      counts: { all: rows.length, engine: tally(rows.map((row) => row.engine)), severity: tally(rows.map((row) => row.severity)),
        disposition: tally(rows.map((row) => row.disposition)) } } });
  });
}
