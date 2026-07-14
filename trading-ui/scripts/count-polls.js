// Counts API requests the dashboard issues over a fixed window, per endpoint.
// Proves the "one fact, one poller" claim instead of estimating it.
// Backend does not need to be up: a failed fetch still costs one request, and
// the poll intervals are unaffected, so the counts are valid either way.
const { chromium } = require('playwright');

const WINDOW_MS = 60_000;
const VIEWPORTS = {
  desktop: { width: 1440, height: 900 },
  mobile: { width: 390, height: 844 },
};

// Collapse ?index=NIFTY etc so the same endpoint polled by N owners aggregates.
const normalize = (url) => new URL(url).pathname;

(async () => {
  const label = process.argv[2] || 'run';
  const browser = await chromium.launch();
  const results = {};

  for (const [name, viewport] of Object.entries(VIEWPORTS)) {
    const ctx = await browser.newContext({ viewport });
    const page = await ctx.newPage();
    const counts = new Map();

    page.on('request', (req) => {
      const u = req.url();
      if (!u.includes('/api/') && !u.includes('/auth/')) return;
      const key = normalize(u);
      counts.set(key, (counts.get(key) || 0) + 1);
    });

    await page.goto('http://localhost:3000', { waitUntil: 'domcontentloaded' });
    await page.waitForTimeout(2000);   // let hydration settle
    counts.clear();                    // measure steady state, not the initial burst
    await page.waitForTimeout(WINDOW_MS);

    const sorted = [...counts.entries()].sort((a, b) => b[1] - a[1]);
    const total = sorted.reduce((s, [, n]) => s + n, 0);
    results[name] = { total, endpoints: sorted };
    await ctx.close();
  }

  await browser.close();

  console.log(`\n========== ${label} ==========`);
  for (const [name, { total, endpoints }] of Object.entries(results)) {
    console.log(`\n--- ${name} — ${total} requests in ${WINDOW_MS / 1000}s (${total} req/min) ---`);
    for (const [ep, n] of endpoints) console.log(`  ${String(n).padStart(3)}  ${ep}`);
  }
  console.log('');
})();

// ---------------------------------------------------------------------------
// Usage (playwright is intentionally NOT a package.json dependency — this is a
// one-off measurement tool, not part of the build):
//
//   npm run build && npm start          # serve the app on :3000
//   npx playwright install chromium     # once
//   node scripts/count-polls.js "label"
//
// The backend does NOT need to be running: a failed fetch still costs one
// request and does not change the poll interval, so the counts are valid.
// This is the gate for the "one fact, one poller" law (docs/UI_ARCHITECTURE.md).
// ---------------------------------------------------------------------------
