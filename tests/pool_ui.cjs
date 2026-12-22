const {chromium}=require("playwright");
const assert=require("node:assert/strict");
(async()=>{
  const [base,url]=process.argv.slice(2);
  const browser=await chromium.launch({channel:"msedge",headless:true});
  try{
    const page=await browser.newPage({viewport:{width:1366,height:760}});
    const errors=[];
    page.on('pageerror', e=>errors.push(e.message));
    page.setDefaultTimeout(6000);
    await page.route('**/*', r=>r.request().url().startsWith(base+'/')&&!/\/(?:_canvas\/update|comfy\/)/.test(r.request().url())?r.continue():r.abort());
    await page.addInitScript(()=>{
      localStorage.setItem("local-infinite-canvas-settings-v2", JSON.stringify({comfy:{
          baseUrl:"http://100.100.137.7:18188",authHeaders:'{"test":"old"}',queryParams:"old=token"}}));
      window.chrome.webview={postMessage(){},addEventListener(){}}});
    await page.goto(base+'/index.html');
    await page.locator('[data-native-share-settings]:visible').first().click();
    await page.locator('#hubOpen:visible').waitFor();
    assert.match(await page.locator('#hubOpen').getAttribute("href"),/^https:\/\/[0-9.]+:8443\/$/);
    assert.equal(await page.locator("#nativePublicSwitch,#nativeRemotePanel,#canvasNetwork").count(),0);
    await page.locator('#poolPanel > summary').click();
    await page.locator('#poolInfo').filter({hasText:'今日'}).waitFor();
    assert.equal(await page.locator('#poolForm [name=enabled]').isChecked(),false);
    assert.ok(await page.locator('#poolForm [name=automatic]').isChecked());
    await page.click('#poolManual summary');
    await page.click('#poolCurrent');
    assert.match(await page.locator('#poolForm [name=routes]').inputValue(),/127\.0\.0\.1:8188/);
    await page.locator('#poolForm [name=enabled]').check();
    await page.fill('#poolForm [name=routes]','测试 '+url+' qwen,h3');
    await page.locator('#poolForm button').filter({hasText:'保存设置'}).click();
    await page.locator('#poolInfo').filter({hasText:'已保存'}).waitFor();
    await page.click('#poolTest');
    await page.locator('#poolInfo').filter({hasText:'空闲'}).waitFor();
    assert.deepEqual(errors,[]);
    console.log('PASS desktop pool permissions / save / device probe');
  }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1})

