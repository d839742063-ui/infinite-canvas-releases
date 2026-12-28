const {chromium}=require('playwright'),assert=require('node:assert/strict'),fs=require('fs'),path=require('path');
(async()=>{
 const browser=await chromium.launch({channel:"msedge",headless:true});
 try{
 const page=await browser.newPage({viewport:{width:1400,height:900}});
 const html=fs.readFileSync(process.argv[2]||path.join(__dirname,'../index.html'),'utf8')
  .replace('  if (sharedCanvas) initSharedWorkspace();','  window.api={addNodeAt,state,renderAll,updateEdgePositions,renderNodes};');
 await page.route("**/*",r=>r.request().url().endsWith('/index.html')?r.fulfill({body:html,contentType:'text/html; charset=utf-8'}):r.abort());
 page.on('pageerror',err=>console.error(err.message));
 await page.goto("http://127.0.0.1:8123/index.html");
 await page.click("#coverEnter");page.once('dialog',d=>d.accept("连线测试"));await page.click("#btnNewProject");
 await page.evaluate(()=>{
   const {state,addNodeAt,renderAll}=api;
   for(const [x,y] of [[80,340],[750,80]]){
    const n=addNodeAt('video',{x,y},{generator:true});Object.assign(n,{x,y,w:360,h:270});
   }
   Object.assign(state.view,{x:0,y:0,zoom:1});renderAll();
 });
 const active=()=>page.evaluate(()=>!!document.querySelector('#tempEdge').getAttribute('d'));
 const from=page.locator(".node .port-out").first(),to=page.locator(".node .port-in").last();
 const move=async loc=>{const r=await loc.boundingBox();await page.mouse.move(r.x+r.width/2,r.y+r.height/2)};
 await move(from);await page.mouse.down();await page.mouse.move(615,315);assert(await active());
 await page.evaluate(()=>window.dispatchEvent(new PointerEvent("pointermove",{pointerId:api.state.interaction.pointerId,pointerType:'mouse',buttons:0,clientX:618,clientY:310})));
 assert.equal(await active(),false,'stale preview after lost release');
 await page.mouse.up();
 await move(from);await page.mouse.down();await move(to);await page.mouse.up();
 assert.equal(await active(),false);
 assert.equal(await page.locator('.edge-path').count(),1);
 const mid=await page.evaluate(()=>{
   const path=document.querySelector('.edge-path');
   const p=path.getPointAtLength(path.getTotalLength()/2).matrixTransform(path.getScreenCTM());
   return {x:p.x,y:p.y};
 });
 await page.mouse.move(mid.x-28,mid.y-28);await page.mouse.down();await page.mouse.move(mid.x+28,mid.y+28);await page.mouse.up();
 assert.equal(await page.locator('.edge-path.selected').count(),1);
 await move(from);await page.mouse.down();await page.mouse.move(610,310);
 await page.evaluate(()=>window.dispatchEvent(new Event("blur")));
 await page.mouse.up();assert.equal(await active(),false);
 await page.evaluate(()=>{api.state.nodes.pop();api.renderNodes();api.updateEdgePositions()});
 assert.equal(await page.locator('.edge-path[d],.edge-hit[d]').count(),0,'stale path for missing node');
 console.log("edge drag, release, blur and missing endpoint passed");
 }finally{await browser.close()}
})();