// Isolated loopback server started in test_device_hub.py. No live accounts.
const {chromium} = require("playwright");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
(async()=>{
  const port=Number(process.argv[2]), origin='https://127.0.0.1:'+port;
  const browser=await chromium.launch({channel:"msedge",headless:true});
  try {
    const ctx=await browser.newContext({ignoreHTTPSErrors:true,viewport:{width:390,height:844},isMobile:true,hasTouch:true});
    const errors=[], seen=[];
    const page=await ctx.newPage();
    page.setDefaultTimeout(10000);
    page.on("pageerror",e=>{errors.push(e.message);console.error("Error:",e.message)});
    page.on("response",r=>{if(r.status()>=400)console.error("Error:",r.status(),new URL(r.url()).pathname)});
    page.on("response",r=>seen.push([new URL(r.url()).pathname,r.status()]));
    await page.route("**/*",r=>new URL(r.request().url()).origin===origin?r.continue():r.abort());
    await page.goto(origin);
    await page.fill('[name=user]','alice');
    await page.fill('[name=password]',process.env.FIXTURE_PASSWORD);
    await page.click('button');
    await page.waitForSelector('article a');
    assert.deepEqual(await page.locator('article strong').allTextContents(),['A','B']);
    for (const n of [0,1]) {
      const link=page.locator('article a').nth(n);
      const prefix=await link.getAttribute("href");
      await link.click();
      await page.waitForFunction(()=>!!window.canvasShared);
      await page.waitForFunction(()=>performance.getEntriesByType('resource').some(s=>s.name.includes('/_shared/workspace')));
      assert.equal(await page.evaluate(()=>window.canvasShared.scope+"/"),prefix);
      assert(seen.some(([p,status])=>p===prefix+'_shared/workspace'&&status===200));
      await page.getByText('切换电脑',{exact:false}).first().click();
      await page.waitForSelector('article a');
    }
    await page.getByText("退出登录").click();
    await page.waitForSelector('[name=password]');
    assert.deepEqual(errors,[]);
    console.log("PASS mobile login / switch A+B / scoped workspace / logout");
    const pc=await browser.newPage();
    pc.setDefaultTimeout(6000);
    pc.on("pageerror",e=>errors.push(e.message));
    await pc.addInitScript(()=>{window.chrome=window.chrome||{};window.chrome.webview={postMessage(){},addEventListener(){}}});
    let posted;
    await pc.route("**/*",async r=>{
      const req=r.request(), url=new URL(req.url());
      if(url.origin!=='http://127.0.0.1:8765')return r.abort();
      if(url.pathname==='/')return r.fulfill({contentType:'text/html; charset=utf-8',body:fs.readFileSync(path.join(__dirname,'../index.html'))});
      if(url.pathname==='/_canvas/share'&&req.method()==='POST'){
        const f=req.postDataJSON();
        if(f.action==="relay-register") posted=f;
        return r.fulfill({json:{computer:"A",first:true,...(posted?{id:'a'.repeat(24),enabled:true,online:true,user:"alice",name:'A',url:origin}:{})}});
      }
      return r.fulfill({json:{}});
    });
    await pc.goto("http://127.0.0.1:8765/");
    await pc.locator("[data-native-share-settings]:visible").first().click();
    await pc.click("#hubMode");
    await pc.fill("#hubForm [name=user]","alice");
    await pc.fill("#hubForm [name=password]",process.env.FIXTURE_PASSWORD);
    await pc.click("#hubSubmit");
    await pc.waitForSelector("#hubSwitch:visible");
    assert.equal(posted.name,"A");
    assert.equal(posted.invite,"");
    assert.deepEqual(errors,[]);
    console.log("PASS desktop settings / registration / switch");
  }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
