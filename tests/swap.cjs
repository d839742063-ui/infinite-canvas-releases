const {chromium}=require('playwright'),assert=require('node:assert/strict'),fs=require('fs'),path=require('path');
(async()=>{
 const browser=await chromium.launch({channel:'msedge',headless:true});
 const p=await browser.newPage({viewport:{width:1440,height:960}});
 p.setDefaultTimeout(4000);
 try {
 const html=fs.readFileSync(path.join(__dirname,'../index.html'),'utf8').replace('  if (sharedCanvas) initSharedWorkspace();',`
 window.test={prepareSwap,videoUpscaleSource,simpleShots,addNodeAt,assetGet,assetPut,renderAll,getNode,normalizeNode,runGeneration,state};
 uploadAssetToComfy=async (blob,name)=>name;
 prepareComfyVideoSocket=async()=>null;
 startProgressWatch=()=>{};
 window.calls=[];
 comfyJson=async (route,opt)=>{
  if(route==="prompt"){
    const req=JSON.parse(opt.body);
    calls.push(req.prompt);
    if(window.loseReceipt){window.uncertain=req.prompt_id;throw new TypeError("network lost");}
    return {prompt_id:"task"+calls.length};
  }
  if(route.startsWith("history/")){
    if(window.holdHistory)return {};
    const key=Object.keys(calls[0]).find(k=>calls[0][k].class_type==="DogkingVideoSplit");
    return {task1:{status:{completed:true},outputs:{[key]:{dogking_index:[1]},"512":{dogking_badge:["saved"]}}}};
  }
 };
 `);
 p.on('pageerror',e=>console.log('PAGE',e.message));
 p.on('dialog',async d=>{console.log(d.message());await d.accept('分镜测试')});
 await p.route("**/*",r=>{
  const u=new URL(r.request().url());
  if(u.pathname==='/index.html')return r.fulfill({body:html,contentType:'text/html; charset=utf-8'});
  if(u.pathname==='/vendor/mediabunny.min.mjs')return r.fulfill({path:path.join(__dirname,'..',u.pathname)});
  if(u.pathname.endsWith('/system_stats'))return r.fulfill({json:{}});
  return r.abort();
 });
 await p.goto('http://127.0.0.1:8123/index.html');
 await p.click('#coverEnter');await p.click('#btnNewProject');
 await p.evaluate(async()=>{
  const m=await import('/vendor/mediabunny.min.mjs');
  const c=document.createElement('canvas');c.width=320;c.height=192;const ctx=c.getContext('2d');
  const o=new m.Output({target:new m.BufferTarget(),format:new m.WebMOutputFormat()});
  const v=new m.CanvasSource(c,{codec:'vp9',bitrate:500000});o.addVideoTrack(v);await o.start();
  for(let i=0;i<48;i++){ctx.fillStyle=i<24?'red':'blue';ctx.fillRect(0,0,320,192);await v.add(i/24,1/24)}
  await o.finalize();window.testBytes=new Uint8Array(o.target.buffer);
  await test.assetPut('clip',new Blob([o.target.buffer],{type:'video/webm'}),{name:'clip.webm'});
  const n=test.addNodeAt('video',{x:580,y:340},{generator:true,asset:{id:'clip',name:'clip.webm',mime:'video/webm'}});
  window.n=n;
 });
 await p.selectOption('select.node-model','h3-swap');
 await p.click('.swap-launch button');
 await p.check('[data-auto]');
 await p.fill('[data-budget]','8');
 await p.fill('[data-name]','测试/换人');
 await p.fill('[data-all]','global');
 await p.setInputFiles('.swap-editor input[accept="image/*"]',[1,2].map(i=>({name:i+'.png',mimeType:'image/png',buffer:Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=','base64')})));
 await p.click('.swap-pics button:first-child');
 await p.evaluate(()=>document.querySelector('.swap-editor video').currentTime=1);
 await p.click('[data-cut]');await p.fill('[data-one]','second');
 await p.click('.swap-pics button:first-child');await p.click('.swap-pics button:last-child');
 await p.check('[data-join]');if(process.env.SWAP_SHOT)await p.locator('.swap-editor').screenshot({path:process.env.SWAP_SHOT});await p.click('.swap-editor [data-save]');
 await p.waitForSelector('.swap-editor',{state:'detached'});
 const saved=await p.evaluate(()=>test.normalizeNode(JSON.parse(JSON.stringify(n))).swapPlan);
 assert.equal(saved.shots.length,2);assert.equal(saved.shots[0].end,1);
 await p.evaluate(()=>test.runGeneration(n));
 await p.waitForFunction(()=>calls.length===2);
 const [a,b]=await p.evaluate(()=>calls),key=Object.keys(a).find(k=>a[k].class_type==='DogkingVideoSplit');
 assert.equal(a['651'].inputs['vram_budget.amount'],8);
 assert.equal(a['512'].inputs['段数'][0],key);assert.equal(a['514'].inputs.value,'测试_换人_'+key);
 assert.equal(b['514'].inputs.value,a['514'].inputs.value);
 assert.equal(b[key].inputs['续接开关'],true);
 assert.equal(b[key].inputs['当前段'],2);
 const seg=JSON.parse(b[key].inputs['分段数据']).segments;
 assert.equal(seg[1].prompt,'second');assert.notEqual(seg[0].images[0],seg[1].images[0]);
 assert.equal(b[key].inputs['全局提示词'],'global');
 console.log('swap passed');
 const bytes=Buffer.from(await p.evaluate(()=>Array.from(window.testBytes)));
 const img='iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=';
 const payload={format:'dogking-seg-prompts',refs:{short:768},segments:[
  {video:'seg_10.mp4',start:0,end:2,prompt:'last <Picture 1>',refs:{images:[{slot:1,file:'人物.png'}]}},
  {video:'seg_02.webm',start:0,end:2,prompt:'first <Picture 1>',refs:{images:[{slot:1,name:'A',data:img,mime:'image/png'}]}}
 ]};
 const os=require('node:os'),dir=fs.mkdtempSync(path.join(os.tmpdir(),'swap-import-'));
 const paths=['seg_10.webm','seg_02.webm','人物.png','shots.json'].map(f=>path.join(dir,f));
 [bytes,bytes,Buffer.from(img,'base64'),JSON.stringify(payload)].forEach((b,i)=>fs.writeFileSync(paths[i],b));
 try{
 const openEmpty=async()=>{
  await p.evaluate(()=>{window.n=test.addNodeAt('video',{x:670,y:360},{generator:true});});
  await p.selectOption('.node.selected select.node-model','h3-swap');
  await p.click('.node.selected .swap-launch button');await p.waitForSelector('.swap-editor');
 };
 await openEmpty();
 await p.setInputFiles('[data-clipsfiles]',paths.slice(0,2));
 await p.waitForSelector('.swap-strip button:nth-child(2)');
 assert.equal(await p.textContent('[data-cliplabel]'),'seg_02.webm');
 await p.setInputFiles('[data-jsonfiles]',paths[3]);
 await p.waitForFunction(()=>document.querySelector('[data-status]').textContent.includes('未找到参考图'));
 await p.setInputFiles('[data-jsonfiles]',paths.slice(2));
 await p.waitForFunction(()=>document.querySelector('[data-one]').value.startsWith('first'));
 await p.click('.swap-strip button:last-child');
 assert.equal(await p.inputValue('[data-one]'),'last <Picture 1>');
 await p.click('.swap-editor [data-cancel]');
 await p.click('.node.selected .swap-launch button');await p.waitForSelector('.swap-editor');
 await p.setInputFiles('[data-folderfiles]',dir);
 await p.waitForFunction(()=>document.querySelector('[data-one]').value.startsWith('first'));
 // Repeat a full import, then replace JSON without saving between imports.
 const again=async(selector,input)=>{
   await p.setInputFiles(selector,input);
   await p.waitForFunction(()=>!document.querySelector('.swap-editor main').inert);
   assert.equal(await p.locator('.swap-pics button').count(),2);
   assert.match(await p.textContent('[data-status]'),/已匹配 2 张图/);
 };
 await again('[data-folderfiles]',dir);
 await again('[data-jsonfiles]',paths.slice(2));
 await again('[data-jsonfiles]',paths.slice(2));
 await p.click('.swap-editor [data-save]');
 await p.waitForSelector('.swap-editor',{state:'detached'});
 const plan=await p.evaluate(()=>test.normalizeNode(JSON.parse(JSON.stringify(n))).swapPlan);
 assert.equal(plan.clips.length,2);assert.equal(plan.shots[1].start,0);assert.notEqual(plan.shots[0].refs[0],plan.shots[1].refs[0]);
 await p.click('.node.selected .swap-launch button');await p.waitForSelector('.swap-editor');
 assert.equal(await p.inputValue('[data-one]'),'first <Picture 1>');
 assert.equal(await p.locator('.swap-pics button').count(),2);
 await again('[data-folderfiles]',dir);
 await p.click('.swap-editor [data-save]');
 await p.waitForSelector('.swap-editor',{state:'detached'});
 assert.equal(await p.evaluate(()=>n.videoRefs.length),2);
 // Simulate a 2.4.15 project with stale copies and one manually added image.
 await p.evaluate(async()=>{
   delete n.swapPlan.importedImages;
   for(let i=0;i<6;i++){
     const r=n.videoRefs[i%2],assetId='legacy'+i;
     await test.assetPut(assetId,(await test.assetGet(r.assetId)).blob,{name:r.name});
     n.videoRefs.push({...r,assetId});
   }
   await test.assetPut('manual',(await test.assetGet(n.videoRefs[0].assetId)).blob,{name:'manual.png'});
   n.videoRefs.push({kind:'image',name:'manual.png',assetId:'manual'});
 });
 await p.click('.node.selected .swap-launch button');await p.waitForSelector('.swap-editor');
 assert.equal(await p.locator('.swap-pics button').count(),3);
 await p.setInputFiles('[data-folderfiles]',dir);
 await p.waitForFunction(()=>!document.querySelector('.swap-editor main').inert);
 assert.equal(await p.locator('.swap-pics button').count(),3);
 await p.click('.swap-editor [data-save]');
 await p.waitForSelector('.swap-editor',{state:'detached'});
 assert.equal(await p.evaluate(()=>n.videoRefs.length),3);
 assert(await p.evaluate(()=>n.videoRefs.some(r=>r.assetId==='manual')));
 await p.click('.node.selected .swap-launch button');await p.waitForSelector('.swap-editor');
 await p.setInputFiles('[data-clipsfiles]',paths.slice(0,2));
 await p.waitForFunction(()=>!document.querySelector('.swap-editor main').inert);
 assert.equal(await p.locator('.swap-pics button').count(),1);
 assert.equal(await p.inputValue('[data-one]'),'');
 console.log('reimport, legacy duplicate cleanup, manual image retention and replacement passed');
 await p.click('.swap-editor [data-cancel]');
 await p.evaluate(()=>{calls.length=0;return Promise.all(Array.from({length:6},()=>test.runGeneration(n)))});
 await p.waitForFunction(()=>test.getNode(n.pendingNodeId)?.comfyVideoJob?.swap?.waiting);
 assert.equal(await p.evaluate(()=>calls.length),1);
 await p.evaluate(()=>{
   window.loseReceipt=true;
   const next=[...document.querySelectorAll('button.run')].find(b=>b.textContent.includes('2/2'));
   if(!next)throw Error('missing next shot button');
   for(let i=0;i<6;i++)next.click();
 });
 await p.waitForFunction(()=>calls.length===2);
 await p.waitForTimeout(400);
 assert.equal(await p.evaluate(()=>calls.length),2);
 assert(await p.evaluate(()=>uncertain===test.getNode(n.pendingNodeId).comfyVideoJob.id));
 console.log('manual, rapid clicks, lost receipt passed');
 const inputs=await p.evaluate(()=>Object.values(calls[0]).find(x=>x.class_type==='DogkingVideoSplit').inputs);
 assert.equal(inputs.视频路径,'');assert.equal(inputs.参考短边,768);
 const rows=JSON.parse(inputs.分段数据).segments;
 assert.equal(rows[1].start,0);assert.equal(rows[0].name,'seg_02.webm');
 assert.notEqual(rows[0].video,rows[1].video);assert.notEqual(rows[0].images[0],rows[1].images[0]);
 await openEmpty();
 await p.setInputFiles('[data-folderfiles]',dir);
 await p.waitForFunction(()=>document.querySelector('[data-one]').value.startsWith('first'));
 await p.selectOption('[data-mode]','单段');
 await p.click('.swap-strip button:last-child');
 await p.click('.swap-editor [data-save]');
 await p.waitForSelector('.swap-editor',{state:'detached'});
 await p.evaluate(()=>{calls.length=0;window.loseReceipt=false;return test.runGeneration(n)});
 await p.waitForTimeout(200);
 assert.equal(await p.evaluate(()=>calls.length),1);
 const single=await p.evaluate(()=>Object.values(calls[0]).find(x=>x.class_type==='DogkingVideoSplit').inputs);
 assert.equal(single.当前段,2);assert.equal(single.输出模式,'单段');
 console.log('single passed');
 await p.evaluate(()=>{
  window.n=test.addNodeAt('video',{x:550,y:300},{generator:true,asset:{id:'clip',name:'simple.webm',mime:'video/webm'}});
  calls.length=0;
 });
 await p.selectOption('.node.selected select.node-model','h3-swap');
 const panel=p.locator('.node.selected .swap-launch');
 assert.equal(await panel.locator('[data-basic-seconds]').inputValue(),'5');
 await panel.locator('[data-basic-seconds]').fill('1');
 await panel.locator('[data-basic-seconds]').blur();
 await panel.locator('[data-basic-files]').setInputFiles({name:'ref.png',mimeType:'image/png',buffer:Buffer.from(img,'base64')});
 await panel.locator('[data-basic-images] img').waitFor();
 await p.locator('.node.selected .node-caption').fill('global <Picture 1>');
 await p.locator('.node.selected .node-caption').blur();
 await p.waitForFunction(()=>n.text.includes('global'));
 assert.equal(await p.evaluate(()=>test.normalizeNode(JSON.parse(JSON.stringify(n))).presetParamsById['h3-swap'].segmentSeconds),1);
 assert.deepEqual(await p.evaluate(()=>test.simpleShots(17.5,5).map(s=>s.end)),[5,10,15,17.5]);
 assert.deepEqual(await p.evaluate(()=>test.simpleShots(15.232,5).map(s=>s.end)),[5,10,15.232]);
 assert.deepEqual(await p.evaluate(()=>test.simpleShots(15.01,5).map(s=>s.end)),[5,10,15.01]);
 await panel.locator('[data-shot-nav] input').fill('2');
 await panel.locator('[data-shot-nav] input').blur();
 await panel.locator('[data-solo]').click();
 await p.waitForSelector('.swap-editor');
 assert.equal(await p.inputValue('[data-current]'),'2');
 assert.equal(await p.inputValue('[data-mode]'),'单段');
 assert.equal(await p.locator('.swap-strip button').count(),2);
 await p.click('.swap-editor [data-cancel]');
 await p.evaluate(async()=>{
   const rec=await test.assetGet('clip');
   await test.assetPut('clip2',rec.blob,{name:'second.webm'});
   window.prevAsset=n.assetId;n.assetId=null;
   for(const id of ['clip','clip2']){
     test.state.nodes.push(test.normalizeNode({id:'src'+id,kind:'video',assetId:id,title:id+'.webm'}));
     test.state.edges.push({from:'src'+id,to:n.id,id:'edge'+id});
   }
   test.renderAll();
 });
 await p.waitForFunction(()=>document.querySelector('.selected [data-basic-length]')?.textContent.includes('已连入 2 条'));
 await p.locator('.node.selected .media-stage video').waitFor();
 await panel.locator('button').first().click();
 await p.waitForFunction(()=>document.querySelector('.swap-editor')?.textContent.includes('4 段'));
 await p.click('.swap-editor [data-cancel]');
 const multi=await p.evaluate(async()=>{
   const g={'587':{inputs:{}},'514':{inputs:{}}};
   await test.prepareSwap(n,g,test.videoUpscaleSource(n),n.text,{segmentSeconds:1,budget:9,shortEdge:960,overlap:5});
   n.assetId=prevAsset;test.state.nodes.splice(-2);test.state.edges.splice(-2);test.renderAll();
   return Object.values(g).find(x=>x.inputs.分段数据).inputs;
 });
 const parts=JSON.parse(multi.分段数据).segments, vids=JSON.parse(multi.分段视频数据).videos;
 assert.deepEqual(parts.map(s=>s.start),[0,1,0,1]);
 assert.equal(vids.length,2);
 assert.notEqual(vids[0].path,vids[1].path);
 assert.deepEqual(parts.map(s=>s.video),vids.flatMap(v=>[v.path,v.path]));
 console.log('linked clips passed');
 await p.evaluate(()=>window.holdHistory=true);
 await p.locator('.node.selected button.run').click();
 await p.waitForFunction(()=>calls.length===2);
 await p.evaluate(()=>window.holdHistory=false);
 await p.waitForFunction(()=>test.getNode(n.pendingNodeId)?.comfyVideoJob?.swap?.index===2);
 assert.equal(await p.evaluate(()=>calls.length),2);
 const simple=await p.evaluate(()=>Object.values(calls[0]).find(x=>x.class_type==='DogkingVideoSplit').inputs);
 const cuts=JSON.parse(simple.分段数据).segments;
 assert.equal(simple.全局提示词,'global <Picture 1>');
 assert.deepEqual(cuts.map(x=>x.end),[1,2]);
 assert.equal(cuts[0].images.length,1);assert.deepEqual(cuts[0].images,cuts[1].images);
 await p.evaluate(()=>{
  window.n=test.addNodeAt('video',{x:540,y:300},{generator:true,asset:{id:'clip',name:'no-ref.webm',mime:'video/webm'}});
  calls.length=0;
 });
 await p.selectOption('.node.selected select.node-model','h3-swap');
 await p.locator('.node.selected .node-caption').fill('no reference');
 await p.locator('.node.selected .node-caption').blur();
 await p.locator('.node.selected button.run').click();
 await p.waitForFunction(()=>calls.length===1);
 const solo=await p.evaluate(()=>Object.values(calls[0]).find(x=>x.class_type==='DogkingVideoSplit').inputs);
 assert.equal(solo.全局提示词,'no reference');
 assert.deepEqual(JSON.parse(solo.分段数据).segments.map(x=>x.images),[[]]);
 console.log('no reference passed');
 console.log('simple controls, shared prompt, reference, cuts and manual queue passed');
 console.log('clip order, missing refs, JSON, folder, reload and queue passed');
 }finally{for(const f of paths)fs.unlinkSync(f);fs.rmdirSync(dir);}
 }catch(e){console.error(e.message,await p.evaluate(()=>[window.n?.status,window.calls?.length,document.querySelector('[data-status]')?.textContent,document.querySelector('.swap-launch')?.outerHTML]));process.exitCode=1}
 finally{await browser.close()}
})();
