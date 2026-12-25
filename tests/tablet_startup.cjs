// Run with Playwright and the Microsoft Edge channel installed.
const { chromium } = require("playwright");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const root = path.resolve(__dirname, "..");
const scope = "/d/" + "a".repeat(24);
const origin = "https://canvas.test";

(async () => {
  const browser = await chromium.launch({ channel: "msedge", headless: true });
  try {
    const context = await browser.newContext({
      viewport: { width: 1024, height: 768 }, hasTouch: true, isMobile: true
    });
    const page = await context.newPage();
    const errors = [];
    page.on("pageerror", error => errors.push(error.message));
    await page.addInitScript(() => {
      delete AbortSignal.timeout;
      delete AbortSignal.any;
      delete AbortSignal.prototype.throwIfAborted;
    });
    const workspace = {
      folders: [{ id: "f1", name: "测试" }],
      projects: [{ id: "p1", folderId: "f1", name: "平板项目",
        data: { version: 2, nodes: [], edges: [], generationHistory: [] } }]
    };
    await page.route("**/*", async route => {
      const url = new URL(route.request().url());
      const file = url.pathname.split("/").pop();
      if (file === "workspace") return route.fulfill({ json: { revision: 1, workspace } });
      if (file === "status") return route.fulfill({ json: {
        application: "infinite-canvas-mobile-v1", comfyManaged: true,
        comfyBase: "http://127.0.0.1:8188"
      } });
      if (["client.js", "mobile.css"].includes(file)) {
        return route.fulfill({ path: path.join(root, "mobile", file) });
      }
      if (url.pathname === scope + "/") {
        const html = fs.readFileSync(path.join(root, "index.html"), "utf8").replace(
          "</head>", '<link rel="stylesheet" href="' + scope + '/_shared/mobile.css">' +
          '<script src="' + scope + '/_shared/client.js"></script></head>');
        return route.fulfill({ contentType: "text/html", body: html });
      }
      return route.fulfill({ status: 404, body: "" });
    });
    await page.goto(origin + scope + "/");
    await page.locator("#coverEnter").waitFor();
    await page.waitForFunction(() => !document.querySelector("#coverEnter").disabled);
    await page.locator("#coverEnter").tap();
    await page.locator('[data-project-action="open"]').first().tap();
    await page.locator("#app").waitFor();
    await page.locator("#btnBackProjects").tap();
    await page.locator('[data-project-action="open"]').first().tap();
    await page.locator("#app").waitFor();
    await page.locator('[data-dock-popup="dockNodeTools"]').tap();
    assert.equal(await page.locator('[data-dock-popup="dockNodeTools"]').getAttribute("aria-expanded"), "true");
    assert.equal(await page.isHidden("#hOpen"), true);
    assert.equal(await page.evaluate(() => typeof AbortSignal.timeout), "function");
    assert.equal(await page.evaluate(() => typeof AbortSignal.any), "function");
    assert.deepEqual(errors, []);
    console.log("PASS tablet startup without modern AbortSignal helpers");
    await context.close();
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
