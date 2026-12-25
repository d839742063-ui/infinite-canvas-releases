const {chromium}=require('playwright'),assert=require('node:assert/strict'),path=require("node:path");
(async()=>{
 const browser=await chromium.launch({channel:'msedge',headless:true});
 const p=await browser.newPage({viewport:{width:1440,height:900}});
 p.setDefaultTimeout(5500);
 try{
 const base=process.argv[2]||"http://127.0.0.1:8123";
 const published=[];
 await p.addInitScript(()=>{window.chrome.webview={};});
 await p.route("**/*",r=>{
   const u=new URL(r.request().url());
   if(u.pathname==="/_canvas/device-defaults"){
     published.push(r.request().postDataJSON());
     return r.fulfill({json:{ok:true}});
   }
   if(!["/index.html","/roughcut.mjs","/vendor/mediabunny.min.mjs"].includes(u.pathname))return r.abort();
   return process.argv[2]?r.continue():r.fulfill({path:path.join(__dirname,'..',u.pathname)});
 });
 p.on('pageerror',e=>console.error(e.message));
 await p.goto(base+'/index.html');
 await p.click("#coverEnter");
 p.once("dialog",d=>d.accept("剪辑测试"));await p.click("#btnNewProject");
 await p.route('**/deepseek/chat',route=>{
   const body=route.request().postDataJSON();
   assert.equal(body.messages.at(-1).content,'你好');
   return route.fulfill({contentType:'text/event-stream',body:'data: {"choices":[{"delta":{"content":"普通对话可用"}}]}\n\ndata: [DONE]\n\n'});
 });
 await p.click('#btnDeepSeek');
 assert.equal(await p.locator('#hOpen').count(),1);
 await p.evaluate(()=>document.querySelector('#deepseekKeySettings').open=true);
 await p.fill('#deepseekKey','test-only');
 await p.press('#deepseekKey','Enter');
 assert.equal(await p.locator('#deepseekKeyForm a').getAttribute('href'),'https://platform.deepseek.com/api_keys');
 await p.fill('#deepseekInput','你好');
 await p.click('#deepseekSend');
 await p.getByText('普通对话可用',{exact:true}).waitFor();
 await p.waitForSelector('#deepseekSend:enabled');
 await p.reload();
 await p.click('#coverEnter');
 if(!await p.locator('#btnDeepSeek').isVisible())await p.getByText('剪辑测试',{exact:true}).first().dblclick();
 await p.click('#btnDeepSeek');
 await p.getByText('普通对话可用',{exact:true}).waitFor();
 assert(published.some(item=>item.key==='test-only' && item.initial.image && item.initial.video));
 console.log('PASS DeepSeek stream and local history');
 } finally {await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
