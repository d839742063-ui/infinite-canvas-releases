// Usage: node tests/transfer_browser.cjs <python.exe> <msedge.exe> [screenshot directory]
const { chromium } = require('playwright');
const { spawn } = require('node:child_process');
const assert = require('node:assert/strict');
const path = require('node:path');
const fixture = spawn(process.argv[2], ['-X', 'utf8', '-B', path.join(__dirname, 'transfer_browser_fixture.py')],
  {windowsHide:true, stdio:['pipe','pipe','inherit']});
const lines = require('node:readline').createInterface({input:fixture.stdout})[Symbol.asyncIterator]();
async function stats(cmd = 'read') {
  fixture.stdin.write(cmd + '\n');
  return JSON.parse((await lines.next()).value);
}
(async () => {
  const conf = JSON.parse((await lines.next()).value);
  const browser = await chromium.launch({executablePath:process.argv[3], headless:true});
  try {
    for (const mode of ['desktop', 'mobile', 'shared']) {
      const start = await stats();
      const isMobile = mode === 'mobile';
      const port = isMobile ? conf.mobile : conf.desktop;
      const origin = 'http://127.0.0.1:' + port;
      const errors = [], starts = [], cancels = [];
      const page = await browser.newPage({viewport:isMobile ? {width:390,height:844} : {width:1350,height:810}});
      page.setDefaultTimeout(8000);
      page.on('pageerror', err => { errors.push(err.message); console.error(err.message); });
      await page.addInitScript(({base, isMobile}) => {
        if (!isMobile) { window.chrome ||= {}; window.chrome.webview = {postMessage(){},addEventListener(){}}; }
        localStorage.setItem('local-infinite-canvas-settings-v2', JSON.stringify({comfy:{baseUrl:base}}));
        window.prompt = () => '传输测试';
      }, {base:conf.base,isMobile});
      await page.route('**/*', async route => {
        const req = route.request(), url = new URL(req.url());
        if (url.origin !== origin) return route.abort();
        if (url.pathname === '/') {
          const response = await route.fetch();
          const body = (await response.text()).replace(/  loadSettings\(\);\r?\n/, 
            '  window.qa = { sendComfyFile, assetPut, assetGet, createProject, state, openComfySettings, localComfyUrl };\n  loadSettings();\n');
          return route.fulfill({response, body});
        }
        if (url.pathname === '/_canvas/update' || url.pathname === '/_canvas/share')
          return route.fulfill({json:{}});
        if (url.pathname === '/comfy/transfer/start') starts.push(req.postDataBuffer()?.length || 0);
        if (url.pathname === '/comfy/transfer/cancel') cancels.push(1);
        return route.continue();
      });
      await page.goto(origin + (mode === 'shared' ? '/?shared=1' : '/'));
      await page.waitForFunction(() => window.qa && (!window.canvasShared || !canvasShared.syncState().firstPoll));
      await page.evaluate(async mode => {
        qa.createProject();
        const data = new Uint8Array(2100001); data[10] = mode.charCodeAt(0);
        const file = new Blob([data],{type:'image/png'});
        await qa.assetPut('trial'+mode, file, {name:'示例.png',kind:'image',mime:'image/png'});
        const record = await qa.assetGet('trial'+mode);
        window.send = () => qa.sendComfyFile(record.blob,'示例.png','参考图');
        await window.send();
        await window.send();
      }, mode);
      assert.deepEqual(starts, mode === 'desktop' ? [2100001,2100001] : [0,0]);
      const after = await stats();
      assert.equal(after.posts - start.posts, 1);
      assert.ok(after.sizes.includes(2100001));
      await stats('stall');
      await page.evaluate(() => {
        window.slow = qa.sendComfyFile(new Blob(['second'],{type:'video/mp4'}),'视频测试.mp4','视频').catch(e => e.name);
      });
      await page.locator('.tx-row[data-state="running"] .tx-note').filter({hasText:'确认'}).first().waitFor();
      if (process.argv[4]) await page.screenshot({path:path.join(process.argv[4], 'canvas-test-' + mode + '.png')});
      await page.locator('.tx-row[data-state="running"] .tx-action').first().click();
      assert.equal(await page.evaluate(() => window.slow),'AbortError');
      assert.equal(cancels.length,1);
      await stats('fail');
      await page.evaluate(async () => {
        await qa.sendComfyFile(new Blob(['retry'],{type:'image/png'}),'重试.png','图片').catch(()=>{});
      });
      await page.locator('.tx-row[data-state="error"] .tx-action').first().click();
      await page.locator('.tx-row[data-state="done"]').filter({hasText:'重试.png'}).waitFor();
      if (!isMobile) {
        await page.evaluate(() => qa.openComfySettings());
        assert.equal(await page.locator('#canvasNetwork').count(), 0);
        await assert.rejects(page.evaluate(() => qa.localComfyUrl("http://100.100.137.7:8188")), /仅支持本机/);
      }
      assert.deepEqual(errors,[]);
      console.log(mode,'passed, transferred bytes to host:',starts.slice(0,2),'upstream uploads:',after.posts-start.posts);
      await page.close();
    }
  } finally { await browser.close(); }
})().catch(e=>{ console.error(e); process.exitCode=1; }).finally(()=>fixture.stdin.end('exit\n'));
