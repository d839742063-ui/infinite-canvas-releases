const {chromium}=require('playwright'),assert=require('node:assert/strict'),path=require("node:path");
(async()=>{
 const browser=await chromium.launch({channel:'msedge',headless:true});
 const p=await browser.newPage({viewport:{width:1440,height:900}});
 p.setDefaultTimeout(5500);
 try{
 const base=process.argv[2]||"http://127.0.0.1:8123";
 await p.route("**/*",r=>{
   const u=new URL(r.request().url());
   if(!["/index.html","/roughcut.mjs","/vendor/mediabunny.min.mjs"].includes(u.pathname))return r.abort();
   return process.argv[2]?r.continue():r.fulfill({path:path.join(__dirname,'..',u.pathname)});
 });
 p.on('pageerror',e=>console.error(e.message));
 await p.goto(base+'/index.html');
 await p.click("#coverEnter");
 p.once("dialog",d=>d.accept("剪辑测试"));await p.click("#btnNewProject");
 await p.evaluate(async()=>{
  const m=await import("/vendor/mediabunny.min.mjs");
  const dt=new DataTransfer();
  for(const [i,color] of ["#bd421e","#1b75b3"].entries()){
   const canvas=document.createElement("canvas");
   canvas.width=i?240:400;canvas.height=i?400:240;
   const ctx=canvas.getContext("2d");
   const output=new m.Output({target:new m.BufferTarget(),format:new m.WebMOutputFormat()});
   const v=new m.CanvasSource(canvas,{codec:"vp9",bitrate:500000});
   output.addVideoTrack(v);
   const a=i?new m.AudioBufferSource({codec:"opus",bitrate:128000}):null;
   if(a)output.addAudioTrack(a);
   await output.start();
   if(a)await a.add(new AudioBuffer({length:48000,sampleRate:48000,numberOfChannels:2}));
   for(let f=0;f<30;f++){ctx.fillStyle=color;ctx.fillRect(0,0,400,400);ctx.fillStyle="white";ctx.fillRect(30+f,80,40,40);await v.add(f/30,1/30)}
   await output.finalize();
   dt.items.add(new File([output.target.buffer],i?"片段B.webm":"片段A.webm",{type:"video/webm"}));
  }
  document.querySelector("#viewport").dispatchEvent(new DragEvent("drop",{dataTransfer:dt,clientX:480,clientY:420,bubbles:true,cancelable:true}));
 });
 await p.waitForFunction(()=>document.querySelectorAll(".node video").length===2);
 await p.keyboard.press('Control+a');
 await p.mouse.click(600,320,{button:"right"});
 await p.click("#contextCut");await p.waitForSelector("#cutExport:enabled");
 assert.equal(await p.locator("#cutStrip button").count(),2);
 await p.waitForFunction(()=>document.querySelectorAll('#cutTrack canvas[data-ready]').length===2,null,{timeout:5000});
 for(const [side,dx] of [['left',70],['right',-60]]){
   const r=await p.locator('.cutGrip.'+side).first().boundingBox();
   const val=()=>p.inputValue(side==='left'?'#cutIn':'#cutOut');
   const prev=Number(await val());
   await p.mouse.move(r.x+9,r.y+40);await p.mouse.down();await p.mouse.move(r.x+9+dx,r.y+40,{steps:6});await p.mouse.up();
   assert((Number(await val())-prev)*dx>0);
 }
 await p.click('#cutReset');
 const zoom=val=>p.locator('#cutZoom').evaluate((el,v)=>{el.value=v;el.dispatchEvent(new Event('input'))},val);
 await zoom(1);
 assert(await p.locator('#cutStrip').evaluate(el=>el.scrollWidth>el.clientWidth));
 await zoom(0);
 await p.locator('.cutTicks').first().click();
 assert(Math.abs(Number(await p.inputValue('#cutSeek'))-.5)<.02);
 await p.waitForFunction(()=>[...document.querySelectorAll('#cutTrack canvas')].every(c=>c.dataset.ready && c.getContext('2d').getImageData(48,32,1,1).data[3]),null,{timeout:5000});
 await p.click("#cutRight");
 await p.fill("#cutIn","0.2");await p.press("#cutIn","Tab");
 await p.fill("#cutOut","0.8");await p.press("#cutOut","Tab");
 await p.locator("#cutSeek").evaluate(el=>{el.value=.5;el.dispatchEvent(new Event("input"))});
 await p.click("#cutSplit");
 assert.equal(await p.locator("#cutStrip button").count(),3);
 await p.click("#cutDelete");
 await p.locator("#cutStrip button").first().click();
 await p.click("#cutPlay");
 await p.waitForFunction(()=>document.querySelector("#cutPlay").textContent.includes("预览"));
 await p.locator("#cutStrip button").first().click();
 await p.waitForTimeout(180);
 if(process.env.CUT_SHOT)await p.locator("#cutDialog").screenshot({path:process.env.CUT_SHOT});
 await p.click("#cutExport");
 await p.waitForSelector("#cutDialog",{state:"hidden",timeout:12000});
 await p.waitForFunction(()=>document.querySelectorAll(".node video").length===3);
 const result=await p.locator(".node video").last().evaluate(async el=>{
   const m=await import("/vendor/mediabunny.min.mjs");
   const b=await(await fetch(el.src)).blob();
   const input=new m.Input({source:new m.BlobSource(b),formats:m.ALL_FORMATS});
   const track=await input.getPrimaryVideoTrack(),sink=new m.CanvasSink(track);
   const colors=[];
   for(const t of [.3,1.15]){const {canvas}=await sink.getCanvas(t);colors.push(Array.from(canvas.getContext("2d").getImageData(120,200,1,1).data))}
   return {duration:await input.computeDuration(),audio:await (await input.getPrimaryAudioTrack()).computeDuration(),colors,mime:b.type};
 });
 console.log(result);
 assert.ok(Math.abs(result.duration-1.3)<.06 && Math.abs(result.audio-1.3)<.06);
 assert.ok(result.colors[0][2]>140&&result.colors[1][0]>140);
 }catch(e){console.error(await p.locator("#cutStatus").textContent().catch(()=>''));throw e}
 finally{await browser.close()}
})().catch(e=>{console.error(e.message);process.exitCode=1})
