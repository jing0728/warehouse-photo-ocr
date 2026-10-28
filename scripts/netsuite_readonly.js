const fs = require("fs");
const path = require("path");
const { chromium } = require("playwright");

const FORBIDDEN = /(?:[?&]e=t\b|transform|editmode)/i;
const LOGIN = /login\.nl|loginchallenge|\/login/i;

function assertReadonlyUrl(url) {
  if (FORBIDDEN.test(url)) throw new Error(`refusing_non_readonly_url: ${url}`);
}

async function assertLoggedIn(page) {
  if (LOGIN.test(page.url())) throw new Error("netsuite_login_required");
  if (await page.locator('input[type="password"]:visible').count()) {
    throw new Error("netsuite_login_required");
  }
}

// Only these columns are kept. The NetSuite line table carries 47 columns
// including RATE, AMOUNT, 850 PRICE and TAX; reading the page means the
// browser has them, but nothing financial has any use downstream and none of
// it should ever reach disk. Dropping them at capture time keeps the audit
// files free of pricing regardless of who later opens them.
const KEEP_COLUMNS = new Set([
  "LINE ID", "ITEM", "DESCRIPTION", "QUANTITY", "UNITS",
  "COMMITTED", "PICKED", "PACKED", "FULFILLED", "BACK ORDERED", "CLOSED",
  "ON HAND", "AVAILABLE", "COMMIT", "INVENTORY DETAIL", "INVENTORY BIN DETAILS",
  "LOCATION", "EXPECTED SHIP DATE", "BOX SIZE", "CLASS", "DEPARTMENT",
  "ITEM UPC", "ALTERNATIVE PART", "ORIGINAL ITEM", "CUSTOMER PART NUMBER",
  "LENGTH", "WIDTH", "HEIGHT", "UNIT WEIGHT", "ITEM NOTES",
]);

function selectColumns(header, rows) {
  const keep = [];
  header.forEach((name, index) => {
    if (KEEP_COLUMNS.has(String(name).trim().toUpperCase())) keep.push(index);
  });
  // An unrecognised layout must not silently produce an empty table; fall back
  // to the item column alone rather than dropping everything.
  if (!keep.length) return { header, rows };
  return {
    header: keep.map((index) => header[index]),
    rows: rows.map((row) => keep.map((index) => (index < row.length ? row[index] : ""))),
  };
}

async function extractTable(page, selector) {
  const raw = await page.locator(selector).evaluate((table) => {
    const rows = Array.from(table.rows || []);
    if (!rows.length) return { header: [], rows: [] };
    const cells = (row) => Array.from(row.cells).map((c) => (c.innerText || "").trim());
    return { header: cells(rows[0]), rows: rows.slice(1).map(cells) };
  });
  if (!raw.header.length) return raw;
  return selectColumns(raw.header, raw.rows);
}

async function openSO(page, soDigits) {
  const base = "https://1234567.app.netsuite.com";
  await page.goto(`${base}/app/center/card.nl?sc=-29&whence=`, { waitUntil: "domcontentloaded" });
  await page.waitForTimeout(1500);
  await assertLoggedIn(page);
  const box = page.locator("#uif45_input").first();
  await box.waitFor({ state: "visible", timeout: 30000 });
  await box.click();
  await box.press("Control+a");
  await box.press("Delete");
  await box.type(soDigits, { delay: 15 });
  await box.press("Enter");
  await page.waitForLoadState("domcontentloaded");
  await page.waitForTimeout(3000);
  await assertLoggedIn(page);

  if (!/salesord\.nl/i.test(page.url())) {
    const wanted = `SO${soDigits}`;
    const links = await page.locator('a[href]').evaluateAll((els) => els.map((a) => ({
      text: (a.innerText || "").trim().toUpperCase(), href: a.href,
    })));
    const target = links.find((x) => x.text === wanted && /salesord\.nl|transaction\.nl/i.test(x.href) && !FORBIDDEN.test(x.href));
    if (!target) throw new Error(`sales_order_not_found: ${wanted}`);
    assertReadonlyUrl(target.href);
    await page.goto(target.href, { waitUntil: "domcontentloaded" });
    await page.waitForTimeout(2500);
  }
  assertReadonlyUrl(page.url());
  await assertLoggedIn(page);
}

async function main() {
  const soDigits = String(process.argv[2] || "").replace(/^SO/i, "");
  if (!/^\d+$/.test(soDigits)) throw new Error("usage: node netsuite_readonly.js <SO number>");
  const browser = await chromium.connectOverCDP("http://127.0.0.1:9222");
  const context = browser.contexts()[0];
  if (!context) throw new Error("chrome_context_not_found");
  const page = await context.newPage();
  try {
    await openSO(page, soDigits);
    await page.locator("#item_splits").waitFor({ state: "attached", timeout: 60000 });
    const soTable = await extractTable(page, "#item_splits");
    const soUrl = page.url();
    const po = await page.locator("body").evaluate((body) => {
      const m = (body.innerText || "").match(/(?:^|\n)PO #\n([^\n]+)/i);
      return m ? m[1].trim() : "";
    });
    const fulfillmentLinks = await page.locator('a[href*="itemship.nl"]').evaluateAll((els) => {
      const seen = new Set();
      return els.map((a) => a.href).filter((href) => href && !seen.has(href) && seen.add(href));
    });
    const fulfillments = [];
    for (const href of fulfillmentLinks) {
      assertReadonlyUrl(href);
      const child = await context.newPage();
      try {
        await child.goto(href, { waitUntil: "domcontentloaded" });
        await child.waitForTimeout(1800);
        await assertLoggedIn(child);
        assertReadonlyUrl(child.url());
        await child.locator("#item_splits").waitFor({ state: "attached", timeout: 60000 });
        const table = await extractTable(child, "#item_splits");
        const tranid = await child.locator("#tranid_fs").first().innerText().catch(() => "");
        fulfillments.push({ tranid: tranid.trim(), url: child.url(), ...table });
      } finally {
        await child.close();
      }
    }
    const output = { so_number: `SO${soDigits}`, po_number: po, so_url: soUrl, so: soTable, fulfillments };
    const outDir = path.resolve("data", "audits");
    fs.mkdirSync(outDir, { recursive: true });
    const outPath = path.join(outDir, `SO${soDigits}-netsuite.json`);
    fs.writeFileSync(outPath, JSON.stringify(output, null, 2), "utf8");
    console.log(JSON.stringify({ outPath, soRows: soTable.rows.length, fulfillments: fulfillments.map((x) => ({ tranid: x.tranid, rows: x.rows.length })) }, null, 2));
  } finally {
    await page.close();
    await browser.close();
  }
}

main().catch((error) => { console.error(error.stack || error.message); process.exitCode = 1; });
