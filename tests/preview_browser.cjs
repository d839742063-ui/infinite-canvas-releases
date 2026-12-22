// Usage: node tests/preview_browser.cjs <python.exe> <msedge.exe>
// All project state is in the temporary loopback fixture. No real assets or GPUs.
const assert = require('node:assert/strict');
const { readFile } = require('node:fs/promises');
const { spawn } = require('node:child_process');
const path = require('node:path');
const { createInterface } = require('node:readline');
const { chromium } = require('playwright');

const fixture = spawn(process.argv[2], ['-X', 'utf8', '-B', path.join(__dirname, 'transfer_browser_fixture.py')],
  { windowsHide: true, stdio: ['pipe', 'pipe', 'inherit'] });
const lines = createInterface({ input: fixture.stdout })[Symbol.asyncIterator]();

function workspace() {
  const node = { type: 'image', kind: 'image', mime: 'image/png', w: 290, h: 240, sizeV2: true };
  const data = {
    version: 2, view: { x: 0, y: 0, zoom: 1 },
    nodes: [
      { ...node, id: 'front', x: 45, y: 80, assetId: 'a' },
      { ...node, id: 'result', x: 45, y: 400, generator: true, resultAssetId: 'a' },
      { ...node, id: 'far', x: 4045, y: 80, assetId: 'b' }
    ],
    edges: [{ id: 'reference', from: 'far', to: 'result' }],
    generationHistory: [{ id: 'h', status: 'done', resultId: 'result', resultAssetId: 'a', kind: 'image' }]
  };
  return { folders: [{ id: 'f', name: 'Test' }], projects: [{ id: 'p', folderId: 'f', name: 'Test', data }] };
}

async function run(browser, origin) {
  const page = await browser.newPage({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true });
  page.setDefaultTimeout(10000);
  const seed = await page.request.put(origin + '/_shared/workspace', {
    headers: { 'X-Canvas-Client': '1' }, data: { revision: 0, workspace: workspace() }
  });
  assert.equal(seed.status(), 200);
  // Encode different dimensions, so a preview used for an edit/export fails the test.
  const [small, full] = (await page.evaluate(() => [640, 1280].map(width => {
    const canvas = document.createElement('canvas');
    canvas.width = width;
    canvas.height = width / 2;
    canvas.getContext('2d').fillRect(0, 0, canvas.width, canvas.height);
    return canvas.toDataURL('image/png').split(',')[1];
  }))).map(data => Buffer.from(data, 'base64'));
  // Chromium's download manager can bypass page.route. Supply real bytes
  // on loopback too, so this checks the authenticated asset route's format.
  const source = await page.request.put(origin + '/_shared/assets/b', {
    headers: { 'Content-Type': 'image/png', 'X-Canvas-Client': '1', 'X-Canvas-Name': 'b.png', 'X-Canvas-Kind': 'image' },
    data: full
  });
  assert.equal(source.status(), 204);
  const reads = [], errors = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.route('**/*', async route => {
    const req = route.request(), url = new URL(req.url());
    if (url.origin !== origin) return route.abort();
    if (url.pathname === '/') {
      const response = await route.fetch();
      const body = (await response.text()).replace('  loadSettings();',
        '  window.qa = { openProject, renderNodes, state, applyView, localAssetGet, assetGet };\n  loadSettings();');
      return route.fulfill({ response, body });
    }
    if (!url.pathname.startsWith('/_shared/assets/')) return route.continue();
    if (url.searchParams.get('download') === '1') return route.continue();
    const id = url.pathname.split('/').pop();
    const preview = url.searchParams.get('preview') === '640';
    reads.push(id + (preview ? ':preview' : ':original'));
    if (reads.length === 1 && preview) return route.fulfill({ status: 503, body: 'busy' });
    if (id === 'b' && reads.filter(read => read === 'b:preview').length === 1) return route.fulfill({ status: 404 });
    const headers = { 'X-Canvas-Kind': 'image', 'X-Canvas-Name': id + '.png', 'Cache-Control': 'no-store' };
    const reduced = preview && id !== 'fallback';
    if (reduced) headers['X-Canvas-Preview'] = '640';
    return route.fulfill({ headers, contentType: 'image/png', body: reduced ? small : full });
  });

  async function open() {
    await page.goto(origin + '/');
    await page.waitForFunction(() => window.qa && !window.canvasShared.syncState().firstPoll);
    await page.evaluate(() => qa.openProject('p'));
  }
  async function displayed(id, width = 640) {
    await page.waitForFunction(({ id, width }) => {
      const img = document.querySelector('.node[data-id="' + id + '"] .media-content img');
      return img?.complete && img.naturalWidth === width;
    }, { id, width });
  }
  try {
    await open();
    await displayed('front');
    await displayed('result');
    assert.equal(await page.locator('.node[data-id="result"] .media-reference-info').evaluate(el => el.open), false);
    assert.deepEqual(reads, ['a:preview', 'a:preview'], '503 retried once, duplicate nodes share the request, no hidden originals');
    assert.equal(await page.evaluate(async () => !!(await qa.localAssetGet('a'))), false);
    assert.equal(await page.evaluate(() => canvasShared.hasAsset('a')), false, 'a preview cannot be a source for generation');

    await page.evaluate(() => qa.renderNodes());
    await displayed('front');
    await displayed('result');
    await open();
    await displayed('front');
    await displayed('result');
    assert.equal(reads.length, 2, 'cached preview must survive node rebuilds and browser reloads');
    await page.evaluate(() => { qa.state.view.x = -4000; qa.applyView(); });
    const far = page.locator('.node[data-id="far"]');
    await far.getByRole('button', { name: /点按重试/ }).tap();
    await displayed('far');
    assert.deepEqual(reads.slice(2), ['b:preview', 'b:preview'], 'panning revealed b and tapping retried it');

    await page.locator('#btnGenerationHistory').tap();
    await page.locator('[data-history-preview="a"] .generation-history-thumbnail').waitFor();
    await page.locator('#closeGenerationHistory').tap();
    await page.locator('#btnAssetLibrary').tap();
    await page.locator('#assetLibraryList .asset-library-preview.has-image').nth(1).waitFor();
    await page.locator('#btnAssetLibrary').tap();
    assert.equal(reads.length, 4, 'history and library must reuse previously loaded previews');

    const original = far.locator('.mobile-original');
    assert.equal(await original.isVisible(), false);
    await far.locator('.media-content img').tap();
    await original.tap();
    await displayed('far', 1280);
    assert.equal(await original.count(), 0);
    assert.deepEqual(reads.slice(4), ['b:original'], 'tapping view original loads the full image only once');

    const widths = await page.evaluate(async () => {
      const record = await qa.assetGet('a');
      const cached = await qa.localAssetGet('a');
      return Promise.all([record, cached].map(async item => {
        const bitmap = await createImageBitmap(item.blob);
        const width = bitmap.width;
        bitmap.close();
        return width;
      }));
    });
    assert.deepEqual(widths, [1280, 1280], 'original requests and cache entries must contain full resolution');
    assert.equal(await page.evaluate(() => canvasShared.hasAsset('a')), true);
    assert.deepEqual(reads.slice(5), ['a:original']);

    const fallback = await page.evaluate(async () => {
      const oldHost = await canvasShared.getPreview('fallback');
      return [oldHost.preview, oldHost.blob.size];
    });
    assert.deepEqual(fallback, [false, full.length]);
    assert.deepEqual(reads.slice(6), ['fallback:preview']);

    await far.locator('.mobile-save').tap();
    const sheet = page.locator('#mobileSaveDialog');
    const link = sheet.getByRole('link', { name: '下载原图' });
    await link.waitFor();
    assert.equal(await link.getAttribute('href'), '/_shared/assets/b?download=1');
    assert.equal(await link.getAttribute('download'), 'b.png');
    const [download] = await Promise.all([page.waitForEvent('download'), link.tap()]);
    assert.deepEqual(await readFile(await download.path()), full);
    await download.delete();
    await sheet.getByRole('button', { name: '打开原图' }).tap();
    await page.waitForFunction(() => document.querySelector('#mobileSaveDialog img')?.naturalWidth === 1280);
    await sheet.getByRole('button', { name: '关闭' }).tap();
    await sheet.waitFor({ state: 'detached' });
    assert.deepEqual(errors, []);
    console.log('Mobile previews passed:', reads.join(', '));
  } catch (error) {
    console.error({ reads, errors });
    throw error;
  }
}

(async () => {
  const { mobile } = JSON.parse((await lines.next()).value);
  const browser = await chromium.launch({ executablePath: process.argv[3], headless: true });
  try {
    await run(browser, 'http://127.0.0.1:' + mobile);
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; }).finally(() => fixture.stdin.end('exit\n'));
