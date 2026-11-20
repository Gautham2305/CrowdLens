import { parseArgs } from "node:util";
import lighthouse from "lighthouse";
import * as chromeLauncher from "chrome-launcher";

const { values } = parseArgs({
  options: {
    url: { type: "string" },
    "chrome-path": { type: "string" },
    formFactor: { type: "string", default: "mobile" },
  },
});

if (!values.url) {
  console.error("Missing --url");
  process.exit(1);
}

const chrome = await chromeLauncher.launch({
  chromePath: values["chrome-path"] || undefined,
  chromeFlags: ["--headless=new", "--disable-gpu"],
});

try {
  const isDesktop = values.formFactor === "desktop";
  const result = await lighthouse(values.url, {
    port: chrome.port,
    output: "json",
    logLevel: "error",
    onlyCategories: ["performance", "accessibility", "best-practices", "seo"],
    formFactor: isDesktop ? "desktop" : "mobile",
    screenEmulation: isDesktop
      ? { mobile: false, width: 1350, height: 940, deviceScaleFactor: 1, disabled: false }
      : { mobile: true, width: 390, height: 844, deviceScaleFactor: 2, disabled: false },
    throttlingMethod: "simulate",
  });

  const lhr = result.lhr;
  const audits = lhr.audits || {};
  const payload = {
    url: lhr.finalDisplayedUrl || values.url,
    formFactor: values.formFactor,
    scores: {
      performance: Math.round((lhr.categories.performance?.score ?? 0) * 100),
      accessibility: Math.round((lhr.categories.accessibility?.score ?? 0) * 100),
      best_practices: Math.round((lhr.categories["best-practices"]?.score ?? 0) * 100),
      seo: Math.round((lhr.categories.seo?.score ?? 0) * 100),
    },
    metrics: {
      lcp_ms: audits["largest-contentful-paint"]?.numericValue ?? null,
      cls: audits["cumulative-layout-shift"]?.numericValue ?? null,
      tbt_ms: audits["total-blocking-time"]?.numericValue ?? null,
      fcp_ms: audits["first-contentful-paint"]?.numericValue ?? null,
      ttfb_ms: audits["server-response-time"]?.numericValue ?? null,
      speed_index_ms: audits["speed-index"]?.numericValue ?? null,
    },
    diagnostics: {
      render_blocking_count: (audits["render-blocking-resources"]?.details?.items || []).length,
      unused_js_bytes: audits["unused-javascript"]?.details?.overallSavingsBytes ?? 0,
      unoptimized_images_count: (audits["uses-optimized-images"]?.details?.items || []).length,
    },
  };
  process.stdout.write(JSON.stringify(payload));
} finally {
  await chrome.kill();
}
