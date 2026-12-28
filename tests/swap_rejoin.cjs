// CLIPS: absolute paths to original Dogking output and three seg_NNNN.mp4 files, separated by |. First two shots must have equal duration.
const {chromium}=require('playwright'),assert=require('node:assert/strict'),fs=require('fs'),path=require('path');
(async()=>{
 const paths=process.env.CLIPS.split('|'),dir=process.env.CANVAS_DIR||process.cwd();
 const browser=await chromium.launch({channel:'msedge',headless:true});
 const p=await browser.newPage({viewport:{width:1440,height:960}});p.setDefaultTimeout(6000);
 try{
 const html=fs.readFileSync(path.join(dir,'index.html'),'utf8').replace('  if (sharedCanvas) initSharedWorkspace();',
 'window.test={addNodeAt,assetGet,assetPut,startProgressWatch,stopProgressWatch,comfyPreviews,renderAll,getNode,state};');
 p.on('pageerror',e=>console.log('PAGE',e.message));p.on('dialog',d=>d.accept('合成测试'));
 await p.route("**/*",r=>{
  const u=new URL(r.request().url());
  if(u.pathname==='/index.html')return r.fulfill({body:html,contentType:'text/html; charset=utf-8'});
  if(u.pathname.endsWith('.mjs'))return r.fulfill({path:path.join(dir,u.pathname),contentType:'text/javascript'});
  if(u.pathname.endsWith('/view')||u.pathname==='/file'){
    const f=u.searchParams.get('filename');
    const file=f?paths.find(x=>path.basename(x)===f):paths[+u.searchParams.get('i')];
    return file?r.fulfill({path:file,contentType:'video/mp4'}):r.fulfill({status:404});
  }
  if(u.pathname.endsWith('/system_stats'))return r.fulfill({json:{}});
  return r.abort();
 });
 await p.goto('http://127.0.0.1:8123/index.html');await p.click('#coverEnter');await p.click('#btnNewProject');
 await p.evaluate(async name=>{
  const {assetPut,addNodeAt,state}=test;
  for(let i of [0,1])await assetPut('a'+i,await (await fetch('/file?i='+i)).blob(),{name:i?'candidate.mp4':name,kind:'video'});
  window.m=addNodeAt('video',{x:1120,y:360},{asset:{id:'a0',name,mime:'video/mp4'}});
  const alt=addNodeAt('video',{x:2000,y:350},{asset:{id:'a1',name:'candidate.mp4',mime:'video/mp4'}});
  alt.swapOutput={index:2,count:3,single:true};
  window.n=addNodeAt('video',{x:500,y:340},{generator:true});
  state.edges.push({id:'e',from:n.id,to:m.id});
 },path.basename(paths[0]));
 await p.selectOption('.node.selected select.node-model','h3-swap');
 await p.click('.node.selected [data-rejoin]');
 await p.click('.swap-strip button:nth-child(2)');
 await p.waitForFunction(()=>[...document.querySelectorAll('.swap-editor video')].every(v=>v.videoWidth));
 await p.click('[data-apply]');await p.waitForSelector('.swap-editor [data-join]:enabled');
 await p.click('[data-undo]');assert(await p.isDisabled('.swap-editor [data-join]'));
 await p.waitForFunction(()=>[...document.querySelectorAll('.swap-editor video')].every(v=>v.videoWidth));
 await p.click('[data-apply]');await p.click('[data-close]');await p.click('.node.selected [data-rejoin]');
 await p.click('.swap-editor [data-join]');await p.waitForSelector('.swap-editor',{state:'detached'});
 assert(await p.evaluate(()=>test.state.nodes.length===4&&m.assetId==='a0'&&test.state.nodes.at(-1).sourceName.startsWith('H3-')));
 console.log("rejoin passed");
 await p.evaluate(()=>{
  const ws={readyState:1,close(){}};
  test.startProgressWatch("p1",m,"x",{"632":{class_type:"MieTelaRef2VASamplerV2"}},{ws,messages:[]});
  const canvas=document.createElement('canvas');
  const event=prompt_id=>ws.onmessage({data:JSON.stringify({type:"mie_tela_live_preview",data:{prompt_id,node_id:"632",mime:"image/webp",data:canvas.toDataURL("image/webp").split(',')[1]}})});
  event("other");if(test.comfyPreviews.has(m))throw Error("wrong prompt");event("p1");
 });
 await p.waitForFunction(()=>[m,n].every(x=>test.comfyPreviews.get(x)?.displayed?.label.includes('Tela')));
 console.log('Tela preview passed');
 }catch(e){console.log(e.message.slice(0,320),await p.locator('.swap-editor [data-status]').allTextContents());process.exitCode=1}
 finally{await browser.close()}
})();
